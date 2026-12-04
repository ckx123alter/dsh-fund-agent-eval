"""基金问答 Agent 本地评测服务。"""
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from typing import Annotated, Literal
import asyncio
import json
import logging
import multiprocessing
import re
import run_service
import case_results
import case_search
import chat_runs
import run_results

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.middleware.trustedhost import TrustedHostMiddleware

from project_paths import FRONTEND_DIR
from eval_store import MAX_FILE_BYTES, ImportLimitError, MissingRecord, require_record, METRICS, MODEL, api_key, clear_batches, db, delete_batch, import_batch, initialize, now, raw_case
from eval_worker import SCORER_VERSION, WorkerStop, work
from failure_diagnosis import diagnose_stored
from eval_store import model_route, validate_base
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


@contextmanager
def evaluation_errors():
    try:
        yield
    except run_service.RunConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except MissingRecord as exc:
        raise HTTPException(404, str(exc)) from exc


def run_command(command, *args):
    require_worker()
    with evaluation_errors():
        return command(*args)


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
        elif (panel_sessions.is_host(token) if path.startswith("/api/chat/") else panel_sessions.accepts(token)):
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
    with evaluation_errors():
        return require_record(con, sql, args)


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
    return await import_upload(request)


async def import_upload(request: Request, expected_sha=None):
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
        return await run_in_threadpool(import_batch,file.file,name,expected_sha)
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


@app.post("/api/batches/{batch}/runs",status_code=202)
def start(batch:str, idempotency_key:str=Header(default=""), mode:Literal["full","incremental"]="full"):
    return run_command(run_service.start_run, batch, idempotency_key, mode)


@app.get("/api/runs/{run}")
def progress(run:str):
    with evaluation_errors():
        return run_results.snapshot(run_results.progress, run)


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
    with evaluation_errors():
        return run_results.snapshot(run_results.summary, run)


@app.post("/api/runs/{run}/report.docx")
def download_word_report(run: str):
    from word_report import build_report
    from report_download import save_report
    filename, contents = build_report(run)
    try:
        path = save_report(filename, contents)
    except OSError as exc:
        raise HTTPException(500, f"报告未保存：{exc.strerror or str(exc)}") from exc
    return {"path": str(path)}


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
        case_results.add_evaluations(con, run, rows)
        return list(rows.values())


@app.get("/api/runs/{run}/cases/{q}")
def case_result(run: str, q: int):
    with evaluation_errors():
        return run_results.snapshot(case_results.read_case_result, run, question=q)


@app.post("/api/runs/{run}/cases/{q}/diagnosis")
def diagnose_case(run:str,q:int):
    with db() as con:
        case = first(con,"SELECT c.* FROM cases c JOIN runs r ON r.batch=c.batch WHERE r.id=? AND c.id=?",(run,q))
    return diagnose_stored(run,q,raw_case(case),None)


@app.post("/api/runs/{run}/retry-diagnoses",status_code=202)
def retry_diagnoses(run:str):
    return run_command(run_service.retry_attribution, run)


@app.post("/api/runs/{run}/rebuild-diagnoses",status_code=202)
def rebuild_diagnoses(run:str):
    return run_command(run_service.rebuild_attribution, run)


@app.post("/api/runs/{run}/retry-failed",status_code=202)
def retry(run:str):
    return run_command(run_service.retry_failed, run)


class ChatStart(BaseModel):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_id: str = Field(min_length=1, max_length=160)
    rerun: bool = False
    path_key: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@app.put("/api/chat/files/{digest}")
async def upload_attachment(digest: str, request: Request):
    if not chat_runs.valid_digest(digest):
        raise HTTPException(422, "无效的附件指纹")
    return await import_upload(request, digest)


@app.post("/api/chat/{session}/start")
def chat_start(session: str, values: ChatStart):
    return run_command(chat_runs.start, session, values.digest, values.request_id, values.rerun, values.path_key)


@app.get("/api/chat/{session}/case")
def chat_case(session: str, question: Annotated[int | None, Query(ge=1-2**53, le=2**53-1)] = None,
              keywords: str | None = None,
              candidate: str | None = None, include_result: bool | None = None,
              digest: str | None = None, path_key: str | None = None,
              filename: str | None = None, run_choice: str | None = None):
    if filename is not None and (digest is not None or path_key is not None
                                 or not filename.strip() or re.search(r"[/\\\x00-\x1f]", filename)):
        raise HTTPException(422, "按文件名查询时请只提供工作台里显示的完整文件名。")
    if run_choice is not None and filename is None:
        raise HTTPException(422, "确认历史评测时请同时提供原文件名。")
    if sum(value is not None for value in (question, keywords, candidate)) != 1:
        raise HTTPException(422, "请提供题号、关键词或已确认的候选项中的一项。")
    if keywords is not None and (not keywords.strip() or len(keywords) > 256):
        raise HTTPException(422, "请提供 1 至 256 个字符的找题关键词。")
    if candidate is not None and not re.fullmatch(r"[0-9a-f]{32}:-?[0-9]{1,16}:(?:result|find)", candidate):
        raise HTTPException(422, "候选项无效，请重新找题。")
    reader = partial(case_search.lookup_case, question=question, keywords=keywords,
                     candidate=candidate, include_result=include_result)
    with evaluation_errors():
        return chat_runs.read_selected(session, reader, digest=digest, path_key=path_key,
                                       filename=filename, run_choice=run_choice)


@app.get("/api/chat/{session}/result")
def chat_result(session: str, digest: str | None = None, question: int | None = None,
                view: Literal["progress", "summary"] = "progress", path_key: str | None = None):
    if question is not None and view == "summary":
        raise HTTPException(422, "整批摘要不能指定题号")
    if question is not None:
        reader = partial(case_results.read_case_result, question=question)
    else:
        reader = run_results.summary if view == "summary" else run_results.chat_progress
    with evaluation_errors():
        return chat_runs.read_selected(session, reader, digest=digest, path_key=path_key)
