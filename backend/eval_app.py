"""基金问答 Agent 本地评测服务。"""
from contextlib import asynccontextmanager
from typing import Literal
import asyncio
import json
import logging
import multiprocessing
import uuid

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.middleware.trustedhost import TrustedHostMiddleware

from project_paths import FRONTEND_DIR
from eval_store import MAX_FILE_BYTES, ImportLimitError, METRICS, MODEL, api_key, clear_batches, db, delete_batch, import_batch, initialize, now, raw_case, run_summary, score_versions, version
from eval_worker import SCORER_VERSION, WorkerStop, work
from failure_diagnosis import diagnose_stored
from eval_store import SOURCE_CHANGED, model_route, run_model, source_id, validate_base
from llm_client import AccountError, account_call
from local_settings import transform
from pydantic import BaseModel, Field
from web_session import PanelSessions


async def supervise_worker(app, ctx, stop):
    worker = None
    loop = asyncio.get_running_loop()
    failures = 0
    try:
        while failures < 4:
            started = loop.time()
            worker = ctx.Process(target=work, args=(stop,), daemon=True)
            try:
                worker.start()
                while worker.is_alive():
                    await asyncio.sleep(0.5)
                worker.join()
                reason = f"退出码 {worker.exitcode}"
            except OSError as exc:
                reason = str(exc)
            logging.error("评测进程异常退出：%s", reason)
            worker.close()
            worker = None
            if loop.time() - started >= 60:
                failures = 0
            failures += 1
            if failures < 4:
                await asyncio.sleep(2 ** (failures-1))
        message = f"评测进程连续恢复失败（{reason}），请重启工作台后重试。"
        app.state.worker_error = message
        with db() as con:
            con.execute("UPDATE runs SET state='failed',finished=?,error=? WHERE state IN ('queued','running')",
                        (now(),message))
    finally:
        stop.set()
        if worker and worker.pid:
            worker.join(2)
            if worker.is_alive():
                worker.terminate()
                worker.join()
            worker.close()


@asynccontextmanager
async def lifespan(app):
    initialize()
    # bootstrap holds the data-directory lock, so manual requests from the old host have ended.
    with db() as con:
        con.execute("""UPDATE diagnoses SET state='error',error='上次归因随工作台退出，请重试。',claim=NULL,started=NULL
                       WHERE state='running' AND claim NOT LIKE 'batch:%'""")
        con.execute("""UPDATE runs SET state='diagnosis_failed' WHERE state='complete' AND EXISTS
                       (SELECT 1 FROM diagnoses WHERE run=runs.id AND state='error')""")
    app.state.worker_error = None
    ctx = multiprocessing.get_context("spawn")
    monitor = asyncio.create_task(supervise_worker(app,ctx,WorkerStop(ctx)))
    try:
        yield
    finally:
        monitor.cancel()
        await asyncio.gather(monitor,return_exceptions=True)


def require_worker():
    if message := getattr(app.state,"worker_error",None):
        raise HTTPException(503,message)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
panel_sessions = PanelSessions()
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost","127.0.0.1","testserver"])


@app.middleware("http")
async def local_write(request:Request, call_next):
    origin = request.headers.get("origin")
    if request.method=="POST" and origin and origin != str(request.base_url).rstrip("/"):
        return JSONResponse({"detail":"请从本地评测页面操作"},status_code=403)
    path = request.url.path
    if path.startswith("/api/") and path != "/api/health":
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if path == "/api/session/launch" and request.method == "POST":
            if ticket := panel_sessions.issue(token):
                return JSONResponse({"ticket": ticket}, headers={"Cache-Control": "no-store"})
        elif path == "/api/session/exchange" and request.method == "POST":
            if session := panel_sessions.exchange(token):
                return JSONResponse({"session": session}, headers={"Cache-Control": "no-store"})
        elif panel_sessions.accepts(token):
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response
        return JSONResponse({"detail": "会话无效或已过期，请从 DSH 重新打开评测工作台。"}, status_code=401,
                            headers={"Cache-Control": "no-store"})
    return await call_next(request)


@app.get("/")
@app.get("/batches")
@app.get("/batches/{batch}/runs/{run}")
def dashboard():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/health")
def health():
    require_worker()
    return {"service": "dsh-fund-agent-eval"}


@app.get("/panel-session.js")
def panel_session_script():
    return FileResponse(FRONTEND_DIR / "panel-session.js", media_type="text/javascript")


class Settings(BaseModel):
    mode: Literal["dsh","custom"] = "custom"  # v0.1 clients only posted base_url and key.
    base_url: str = Field(default="", max_length=2048)
    key: str = Field(default="", max_length=4096)


@app.get("/api/settings")
def settings():
    with db() as con:
        row = con.execute("SELECT base_url FROM model_settings WHERE id=1").fetchone()
    route = model_route()
    return {"mode": route["mode"], "configured": row is not None, "base_url": row[0] if row else "",
            "account_model": route["account_model"], "custom_model": MODEL}


@app.post("/api/settings")
def save_settings(values: Settings, request: Request):
    if request.headers.get("x-fund-eval-settings") != "1":
        raise HTTPException(403, "请从评测工作台修改配置。")
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM runs WHERE state IN ('queued','running')").fetchone() or con.execute(
                "SELECT 1 FROM diagnoses WHERE state='running'").fetchone():
            raise HTTPException(409, "评测或归因进行中，请完成后修改模型设置。")
        con.execute("UPDATE model_route SET mode=? WHERE id=1", (values.mode,))
        if values.mode == "dsh":
            return {"mode": "dsh"}
        try:
            base = validate_base(values.base_url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        row = con.execute("SELECT base_url,secret FROM model_settings WHERE id=1").fetchone()
        key = values.key.strip()
        if not key and (row is None or base != validate_base(row["base_url"])):
            raise HTTPException(422, "首次配置或更换服务地址时，请填写对应的 API Key。")
        secret = transform(key.encode(), True) if key else row["secret"]
        con.execute("INSERT OR REPLACE INTO model_settings VALUES(1,?,?)", (base, secret))
    return {"mode": "custom", "configured": True}


@app.get("/batches/{batch}/traces")
def trace_page(batch:str):
    return FileResponse(FRONTEND_DIR / "traces.html")


@app.get("/batches/{batch}/trace-criteria.js")
def criteria_asset(batch:str):
    return FileResponse(FRONTEND_DIR / "trace-criteria.js",media_type="text/javascript")


def first(con,sql,args):
    row = con.execute(sql,args).fetchone()
    if row is None:
        raise HTTPException(404,"没有找到该批次、题目或评测记录")
    return dict(row)


def batch_info(con,batch):
    info = first(con,"SELECT id,name,created,n FROM batches WHERE id=?",(batch,))
    info["runs"] = [dict(r) for r in con.execute("SELECT id,state,created FROM runs WHERE batch=? ORDER BY created DESC",(batch,))]
    return info


@app.get("/api/batches")
def batches():
    with db() as con:
        return [batch_info(con,r[0]) for r in con.execute("SELECT id FROM batches ORDER BY created DESC")]


class UploadTooLarge(MultiPartException):
    pass


@app.post("/api/batches",status_code=201)
async def upload(request:Request):
    # 文件之外留出 multipart 文件名、边界和部件头的空间。
    maximum = MAX_FILE_BYTES + 64 * 1024
    length = request.headers.get("content-length")
    if length and length.isdecimal() and int(length) > maximum:
        raise HTTPException(413,"上传超过 256 MiB 文件限制")
    if request.headers.get("content-type","").split(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(422,"请上传 JSONL 文件")

    async def limited_stream():
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > maximum:
                raise UploadTooLarge("上传超过 256 MiB 文件限制")
            yield chunk

    try:
        form = await MultiPartParser(request.headers,limited_stream(),max_files=1,max_fields=0).parse()
    except UploadTooLarge as exc:
        raise HTTPException(413,exc.message) from exc
    except MultiPartException as exc:
        raise HTTPException(422,exc.message) from exc
    try:
        file = form.get("file")
        if not isinstance(file,UploadFile):
            raise HTTPException(422,"缺少轨迹文件")
        name = (file.filename or "轨迹.jsonl").replace("\\","/").split("/")[-1]
        return await run_in_threadpool(import_batch,file.file,name)
    except ImportLimitError as exc:
        raise HTTPException(413,str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc
    finally:
        await form.close()


@app.post("/api/batches/clear")
def clear_batch_list(batch_ids:list[str]):
    try:
        return clear_batches(batch_ids)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@app.post("/api/batches/{batch}/delete")
def remove_batch(batch:str):
    try:
        return delete_batch(batch)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@app.get("/api/batches/{batch}/cases")
def cases(batch:str,offset:int=Query(0,ge=0),limit:int=Query(200,ge=1,le=500)):
    with db() as con:
        info = batch_info(con,batch)
        items = con.execute("SELECT id,question,category,tool FROM cases WHERE batch=? ORDER BY pos LIMIT ? OFFSET ?",(batch,limit,offset))
        return {"batch":info,"cases":[dict(c) for c in items]}


@app.get("/api/batches/{batch}/cases/{q}")
def read_case(batch:str,q:int):
    with db() as con:
        return raw_case(first(con,"SELECT * FROM cases WHERE batch=? AND id=?",(batch,q)))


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
        raise HTTPException(409, "查询模型期间配置已变化，请确认模型设置后重试。")
    if route["mode"] == "dsh":
        selected = route["account_model"]
        if catalog is None:
            raise NeedAccountModels(selected)
        _, available, error = catalog
        if not available:
            raise HTTPException(409, error or "当前 DSH 账户没有可用的评测模型。")
        if selected not in available:
            if (con.execute("SELECT 1 FROM runs WHERE state IN ('queued','running')").fetchone()
                    or con.execute("SELECT 1 FROM diagnoses WHERE state='running'").fetchone()):
                raise HTTPException(409, "当前评测模型已不可用，请等正在运行的任务结束后重试。")
            selected = available[0]
            con.execute("UPDATE model_route SET account_model=? WHERE id=1", (selected,))
        return "deepseek-account/" + selected
    try:
        if not api_key():
            raise HTTPException(409,"请先打开批次页的「模型设置」，填写服务地址和 API Key。")
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    return MODEL


def enqueue_run(con, batch, request_id, model, retry_of=None, incremental=False):
    require_worker()
    if SCORER_VERSION != version():
        raise HTTPException(409,"评测代码已更新，请重启工作台。")
    rid = uuid.uuid4().hex
    con.execute("""INSERT INTO runs(id,batch,request,state,created,model,version,retry_of,incremental,source_id)
                   VALUES(?,?,?,'queued',?,?,?,?,?,?)""",
                (rid,batch,request_id or uuid.uuid4().hex,now(),model,SCORER_VERSION,retry_of,int(incremental),source_id()))
    return {"id":rid}


@app.post("/api/batches/{batch}/runs",status_code=202)
def start(batch:str, idempotency_key:str=Header(default=""), mode:Literal["full","incremental"]="full"):
    return queue_action(start_in_queue, batch, idempotency_key, mode)


def start_in_queue(con, catalog, batch, idempotency_key, mode):
    first(con,"SELECT id FROM batches WHERE id=?",(batch,))
    existing = con.execute("""SELECT id FROM runs WHERE batch=? AND (request=? OR state IN ('queued','running'))
                            ORDER BY (request=?) DESC LIMIT 1""",(batch,idempotency_key,idempotency_key)).fetchone()
    if existing:
        return {"id":existing[0]}
    return enqueue_run(con,batch,idempotency_key,prepare_run_model(con,catalog),incremental=mode=="incremental")


@app.get("/api/runs/{run}")
def progress(run:str):
    with db() as con:
        info = first(con,"SELECT * FROM runs WHERE id=?",(run,))
        batch = batch_info(con,info["batch"])
        counts = {k:{"done":0,"skipped":0,"error":0,"blocked":0} for k in METRICS}
        for key,state,n in con.execute("SELECT metric,state,count(*) FROM scores WHERE run=? AND state!='pending' GROUP BY metric,state",(run,)):
            counts[key][state]=n
        done = con.execute("""SELECT COUNT(*) FROM (SELECT q FROM scores WHERE run=? AND state IN ('done','skipped')
                            GROUP BY q HAVING COUNT(*)=?)""",(run,len(METRICS))).fetchone()[0]
        return {**info,"batch_name":batch["name"],"n":batch["n"],"finished_cases":done,"counts":counts,"metrics":METRICS,
                "source_changed": info["source_id"] != source_id() or info["model"] != run_model()}


@app.post("/api/batches/{batch}/runs/{run}/delete")
def remove_run(batch:str,run:str):
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        info = first(con,"SELECT state,created,model FROM runs WHERE batch=? AND id=?",(batch,run))
        if info["state"] in ("queued","running"):
            raise HTTPException(409,"本次评测正在进行，请在结束后删除。")
        if con.execute("SELECT 1 FROM diagnoses WHERE run=? AND state='running'",(run,)).fetchone():
            raise HTTPException(409,"本轮正在归因，请在结束后删除。")
        con.execute("INSERT INTO deleted_run_sources(id,batch,created,model) VALUES(?,?,?,?)",
                    (run,batch,info["created"],info["model"]))
        con.execute("DELETE FROM judge_responses WHERE run=?",(run,))
        con.execute("DELETE FROM diagnoses WHERE run=?",(run,))
        con.execute("DELETE FROM scores WHERE run=?",(run,))
        con.execute("UPDATE runs SET retry_of=NULL WHERE retry_of=?",(run,))
        con.execute("DELETE FROM runs WHERE id=?",(run,))
        latest = con.execute("""SELECT id FROM runs WHERE batch=? AND state NOT IN ('queued','running')
                                ORDER BY created DESC,id DESC LIMIT 1""",(batch,)).fetchone()
        return {"latest": latest["id"] if latest else None}


@app.get("/api/batches/{batch}/sources/{source}")
def source_run_info(batch:str,source:str):
    with db() as con:
        row = con.execute("""SELECT 1 AS available,created,model FROM runs WHERE id=? AND batch=?
                             UNION ALL SELECT 0,created,model FROM deleted_run_sources WHERE id=? AND batch=?""",
                          (source,batch,source,batch)).fetchone()
        # Older installations kept the reference ID even after deleting the source.
        return {"id":source,"available":bool(row and row["available"]),
                "created":row["created"] if row else None,"model":row["model"] if row else None}


@app.get("/api/runs/{run}/summary")
def summary(run:str):
    with db() as con:
        con.execute("BEGIN")
        info = first(con,"SELECT * FROM runs WHERE id=?",(run,))
        cases = con.execute("SELECT * FROM cases WHERE batch=?", (info["batch"],)).fetchall()
        scores = con.execute("SELECT q,metric,state,score,reason FROM scores WHERE run=?", (run,)).fetchall()
        diagnoses = con.execute("SELECT q,issues FROM diagnoses WHERE run=? AND state='done'", (run,)).fetchall()
        versions = score_versions(con, run)
        diagnosis_errors = con.execute("SELECT COUNT(*) FROM diagnoses WHERE run=? AND state='error'",(run,)).fetchone()[0]
        return {**run_summary(info, cases, scores, diagnoses), "score_versions": versions, "state": info["state"],
                "diagnosis_errors": diagnosis_errors,
                "requires_new_run": requires_new_run(info, versions)}


@app.get("/api/runs/{run}/cases")
def scored_cases(run:str,offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=500),
                 sort:str="id",direction:Literal["asc","desc"]="asc"):
    with db() as con:
        info = first(con,"SELECT batch FROM runs WHERE id=?",(run,))
        params = (info["batch"],limit,offset)
        order = "DESC" if direction=="desc" else "ASC"
        query = f"SELECT id,question FROM cases WHERE batch=? ORDER BY id {order} LIMIT ? OFFSET ?"
        if sort != "id":
            if sort not in METRICS:
                raise HTTPException(422,"未知的排序指标")
            query = f"""SELECT c.id,c.question,
                       CASE WHEN s.state IN ('done','skipped') AND s.score IN (0,1)
                            THEN s.score END AS grade
                       FROM cases c LEFT JOIN scores s ON s.run=? AND s.q=c.id AND s.metric=?
                       WHERE c.batch=? ORDER BY grade IS NULL, grade {order}, c.pos LIMIT ? OFFSET ?"""
            params = (run,sort,*params)
        rows = {r["id"]:{"id":r["id"],"question":r["question"],"scores":{}} for r in con.execute(query,params)}
        if rows:
            params = ",".join("?" for _ in rows)
            for r in con.execute(f"SELECT * FROM scores WHERE run=? AND q IN ({params})",(run,*rows)):
                rows[r["q"]]["scores"][r["metric"]] = {**dict(r),"steps":json.loads(r["steps"] or "[]")}
            for r in con.execute(f"SELECT * FROM diagnoses WHERE run=? AND q IN ({params})",(run,*rows)):
                rows[r["q"]]["diagnosis"] = {"state":r["state"],"issues":json.loads(r["issues"]),"error":r["error"],"source_run":r["source_run"]}
        return list(rows.values())


@app.post("/api/runs/{run}/cases/{q}/diagnosis")
def diagnose_case(run:str,q:int):
    with db() as con:
        case = first(con,"SELECT c.* FROM cases c JOIN runs r ON r.batch=c.batch WHERE r.id=? AND c.id=?",(run,q))
    return diagnose_stored(run,q,raw_case(case),None)


def requires_new_run(info, versions, model=None):
    return (info["version"] != SCORER_VERSION or info["model"] != (model or run_model())
            or any(v["version"] != SCORER_VERSION for v in versions))


@app.post("/api/runs/{run}/retry-diagnoses",status_code=202)
def retry_diagnoses(run:str):
    return queue_action(queue_diagnoses, run)


def queue_diagnoses(con, catalog, run):
    info = first(con,"SELECT state,batch,model,source_id,diagnosis_only FROM runs WHERE id=?",(run,))
    require_worker()
    if info["diagnosis_only"] and info["state"] in ("running","queued"):
        return {"id":run}
    if con.execute("SELECT 1 FROM runs WHERE batch=? AND state IN ('queued','running')",(info["batch"],)).fetchone():
        raise HTTPException(409,"请等同批次正在进行的评测结束后再重试归因。")
    if info["state"] == "failed" and not info["diagnosis_only"]:
        raise HTTPException(409,"请先恢复中断的评分任务。")
    failed = con.execute("SELECT 1 FROM diagnoses WHERE run=? AND state='error' LIMIT 1",(run,)).fetchone()
    if failed or (info["state"]=="failed" and info["diagnosis_only"]):
        if info["source_id"] != source_id() or info["model"] != prepare_run_model(con, catalog):
            raise HTTPException(409, SOURCE_CHANGED)
        if info["state"] == "failed":
            con.execute("""UPDATE diagnoses SET state='queued',claim=NULL,started=NULL WHERE run=?
                           AND state='running' AND claim LIKE 'batch:%'""",(run,))
        con.execute("UPDATE diagnoses SET state='queued',error='',claim=NULL,started=NULL WHERE run=? AND state='error'",(run,))
        con.execute("UPDATE runs SET state='queued',finished=NULL,error=NULL,diagnosis_only=1 WHERE id=?",(run,))
    return {"id":run}


@app.post("/api/runs/{run}/retry-failed",status_code=202)
def retry(run:str):
    return queue_action(queue_failed_scores, run)


def queue_failed_scores(con, catalog, run):
    info = first(con,"SELECT state,batch,version,model,source_id,diagnosis_only FROM runs WHERE id=?",(run,))
    require_worker()
    if info["diagnosis_only"] and info["state"]=="failed":
        raise HTTPException(409,"请使用「仅重试失败归因」恢复归因任务。")
    versions = score_versions(con, run)
    uncertain = len(versions) > 1 or any(not v["version"] for v in versions)
    if info["state"] not in ("partial","failed") and not (info["state"] in ("complete","diagnosis_failed") and uncertain):
        return {"id":run}
    if SCORER_VERSION != version():
        raise HTTPException(409,"评测代码已更新，请重启工作台后重试。")
    if info["source_id"] != source_id():
        raise HTTPException(409, SOURCE_CHANGED)
    model = prepare_run_model(con, catalog)
    if info["model"] != model:
        raise HTTPException(409, SOURCE_CHANGED)
    new_round = requires_new_run(info, versions, model)
    if new_round:
        existing = con.execute("SELECT id FROM runs WHERE retry_of=? AND version=? AND model=? AND source_id=?",
                               (run,SCORER_VERSION,model,info["source_id"])).fetchone()
        if existing:
            return {"id":existing[0]}
    if con.execute("SELECT id FROM runs WHERE batch=? AND state IN ('queued','running')",(info["batch"],)).fetchone():
        raise HTTPException(409,"同批次有其他评测正在运行")
    if new_round:
        return enqueue_run(con,info["batch"],None,model,retry_of=run)
    con.execute("UPDATE scores SET state='pending',reason='',steps='[]',score=NULL,model=NULL,version=NULL WHERE run=? AND state IN ('error','blocked')",(run,))
    con.execute("UPDATE runs SET state='queued',finished=NULL,error=NULL,retry_version=? WHERE id=?",(SCORER_VERSION,run))
    return {"id":run}



