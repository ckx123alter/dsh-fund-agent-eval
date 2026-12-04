"""模型裁判共用的 HTTP 请求并发上限。"""
import json
import hashlib
import inspect
import os
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from http.client import HTTPException, IncompleteRead
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import psutil

from eval_store import ACCOUNT_ENDPOINT, DATA, SOURCE_CHANGED, chat_endpoint, db


_session = ContextVar("judge_session", default=None)


def validator_version(*parts):
    # 提示词和模型参数由实际请求体覆盖；这里仅标记解析、校验及其依赖。
    pieces = [inspect.getsource(part) if callable(part) else repr(part) for part in parts]
    return hashlib.sha256("\0".join(pieces).encode()).digest()


class JudgmentSession:
    def __init__(self, run, q, module, incremental, validators):
        self.run, self.q, self.module = run, q, module
        self.incremental = incremental
        self.validators = validators
        self.signature = self.source = self.reply = None
        self.replayed = set()

    def lookup(self, request):
        h = hashlib.sha256(self.module.encode() + self.validators)
        h.update(request.full_url.encode() + b"\0" + request.data)
        self.signature = h.hexdigest()
        self.source = self.reply = None
        if self.incremental and self.signature not in self.replayed:
            with db() as con:
                row = con.execute("""SELECT j.run,j.reply FROM judge_responses j
                    JOIN runs r ON r.id=j.run WHERE j.q=? AND j.signature=? AND r.id!=?
                    AND (r.batch,r.model,r.source_id)=(SELECT batch,model,source_id FROM runs WHERE id=?)
                    AND r.state IN ('complete','diagnosis_failed','partial')
                    ORDER BY r.created DESC LIMIT 1""",(self.q,self.signature,self.run,self.run)).fetchone()
            if row:
                self.source = row["run"]
                self.replayed.add(self.signature)
                return json.loads(row["reply"])


@contextmanager
def judgment_session(run,q,module,incremental,validators):
    session = JudgmentSession(run,q,module,incremental,validators)
    token = _session.set(session)
    try:
        yield session
    finally:
        _session.reset(token)


def accept_reply():
    """仅保存已通过业务校验的答复。缓存命中同样经过本轮的解析、漏斗和校验。"""
    session = _session.get()
    if session and session.reply is not None:
        with db() as con:
            con.execute("""INSERT OR REPLACE INTO judge_responses(run,q,signature,reply)
                           SELECT id,?,?,? FROM runs WHERE id=?""",
                        (session.q,session.signature,json.dumps(session.reply,ensure_ascii=False),session.run))
        session.reply = None
    return session.source if session else None


def retry_judgment(exc):
    """首次模型调用失败后决定是否补评。网络错误稍作退避，格式错误可立即重试。"""
    if isinstance(exc, AccountError):
        if exc.code == 422:  # An incomplete model reply can be judged again.
            return True
        if not exc.transient:
            return False
    elif isinstance(exc, HTTPError):
        if exc.code not in (408, 429) and not 500 <= exc.code < 600:
            return False
    elif not isinstance(exc, (OSError, HTTPException)):
        return isinstance(exc, (ValueError, KeyError, IndexError, TypeError, AttributeError))
    time.sleep(1)
    return True


def max_concurrency():
    value = os.getenv("LLM_MAX_CONCURRENCY", "").strip() or "6"
    if not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise ValueError("LLM_MAX_CONCURRENCY 须为正整数")
    return int(value)


def remove_dead_requests(con):
    # PID 可被系统复用，用进程创建时间辨别旧 worker 的排队项。
    for pid, born in con.execute("SELECT DISTINCT pid,born FROM requests").fetchall():
        try:
            alive = psutil.Process(pid).create_time() == born
        except psutil.NoSuchProcess:
            alive = False
        except psutil.AccessDenied:
            continue
        if not alive:
            con.execute("DELETE FROM requests WHERE pid=? AND born=?",(pid,born))


def admit_request(con, ticket, limit):
    """事务内选择下一个请求，各类内部按入队顺序取。"""
    con.execute("BEGIN IMMEDIATE")
    active = dict(con.execute("SELECT kind,COUNT(*) FROM requests WHERE active=1 GROUP BY kind"))
    if sum(active.values()) >= limit:
        return False
    waiting = dict(con.execute("SELECT kind,MIN(id) FROM requests WHERE active=0 GROUP BY kind"))
    diagnosis_share = max(1, limit//3)
    if limit > 1 and len(waiting) == 2:
        if active.get("diagnosis",0) >= diagnosis_share:
            del waiting["diagnosis"]
        elif active.get("score",0) >= limit-diagnosis_share:
            del waiting["score"]
    if not waiting or ticket != min(waiting.values()):
        return False
    con.execute("UPDATE requests SET active=1 WHERE id=?",(ticket,))
    return True


@contextmanager
def shared_request_slot():
    # API、worker 和独立联合脚本共用配额。网络请求期间不持有数据库事务。
    slots = DATA / "llm-slots"
    slots.mkdir(parents=True, exist_ok=True)
    limit = max_concurrency()
    session = _session.get()
    kind = "diagnosis" if session and session.module=="failure_diagnosis" else "score"
    pid = os.getpid()
    born = psutil.Process(pid).create_time()
    with closing(sqlite3.connect(slots / "queue.sqlite3", timeout=30)) as con:
        with con:
            con.execute("""CREATE TABLE IF NOT EXISTS requests(
                id INTEGER PRIMARY KEY, pid INTEGER, born REAL, kind TEXT, active INTEGER)""")
            ticket = con.execute("INSERT INTO requests(pid,born,kind,active) VALUES(?,?,?,0)",
                                 (pid,born,kind)).lastrowid
        try:
            cleanup_at = time.monotonic()+1
            while True:
                with con:
                    admitted = admit_request(con,ticket,limit)
                    if not admitted and time.monotonic() >= cleanup_at:
                        remove_dead_requests(con)
                        cleanup_at = time.monotonic()+1
                if admitted:
                    break
                time.sleep(0.05)
            yield
        finally:
            with con:
                con.execute("DELETE FROM requests WHERE id=?",(ticket,))


class AccountError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code
        self.transient = code in (408, 429, 500, 502, 503, 504)


class IncompleteModelReply(ValueError):
    """模型服务有响应，但没有给出完整结果。"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def account_call(path, data=None, timeout=12):
    base = os.getenv("FUND_EVAL_BRIDGE_URL", "")
    token = os.getenv("FUND_EVAL_BRIDGE_TOKEN", "")
    prefix = "http://127.0.0.1:"
    if not base.startswith(prefix) or not base.removeprefix(prefix).isdigit() or not token:
        raise AccountError("请在 DSH 桌面端打开插件，以使用 DSH 账户。")
    request = Request(base + path, data=data, headers={"Authorization": "Bearer " + token,
                                                       "Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            detail = json.load(exc).get("detail")
        except (ValueError, OSError):
            detail = None
        raise AccountError(detail or "DSH 账户模型服务未就绪。", exc.code) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise AccountError("连接 DSH 账户模型服务失败，请重新打开插件后重试。", 503) from exc


def judge_request(endpoint, data, key):
    headers = {"Content-Type": "application/json"}
    if key is not None:
        if key.endpoint != endpoint:
            raise ValueError(SOURCE_CHANGED)
        headers["Authorization"] = "Bearer " + key.token
    elif endpoint != ACCOUNT_ENDPOINT:
        raise ValueError("请在批次页的「模型设置」中配置自定义 API Key。")
    return Request(endpoint, data=data, headers=headers)


def request_json(request, *, timeout):
    session = _session.get()
    if session:
        cached = session.lookup(request)
        if cached is not None:
            return cached
    with shared_request_slot():
        if request.full_url == ACCOUNT_ENDPOINT:
            body = account_call("/judge", request.data, timeout)
        else:
            with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
                body = json.load(response)
    if session and isinstance(body,dict) and isinstance(body.get("choices"), list) and body["choices"]:
        choice = body["choices"][0]
        if isinstance(choice, dict) and isinstance(choice.get("message"), dict):
            session.reply = {"choices":[{"finish_reason":choice.get("finish_reason"),
                                         "message":{"content":choice["message"].get("content")}}]}
    return body


def validate_steps(cited, allowed, *, required):
    if not isinstance(cited, list):
        raise ValueError("steps 须为数组")
    if required and not cited:
        raise ValueError("判定须至少引用一个支持结论的真实步骤号")
    if any(type(seq) is not int or seq not in allowed for seq in cited):
        raise ValueError("steps 只能引用本题输入中的整数步骤号")
    if len(cited) != len(set(cited)):
        raise ValueError("steps 中的步骤号不能重复")


def request_judgment(payload, key, model, rubric):
    body = {"model": model, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": rubric},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]}
    req = judge_request(chat_endpoint(), json.dumps(body, ensure_ascii=False).encode("utf-8"), key)
    for attempt in range(3):
        try:
            answer = request_json(req, timeout=120)
            choices = answer.get("choices") if isinstance(answer, dict) else None
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise IncompleteModelReply("模型响应缺少候选答案")
            choice = choices[0]
            reason = choice.get("finish_reason")
            if reason == "content_filter":
                raise ValueError("模型服务的内容过滤规则阻止了本次输出")
            if reason == "length":
                raise IncompleteModelReply("模型达到输出长度上限，结果被截断")
            if reason != "stop":
                raise IncompleteModelReply(f"模型未正常结束输出（{reason or '缺少结束标记'}）")
            message = choice.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise IncompleteModelReply("模型未返回文本结果")
            return content
        except (json.JSONDecodeError, UnicodeDecodeError, IncompleteRead) as exc:
            raise IncompleteModelReply("模型响应正文为空、不完整或无法解析") from exc
        except AccountError as exc:
            if exc.code == 422:
                raise IncompleteModelReply(str(exc)) from exc
            if not exc.transient or attempt == 2:
                raise
        except HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)
