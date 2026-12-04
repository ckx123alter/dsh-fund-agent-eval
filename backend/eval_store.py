"""批次原文、按题索引和可恢复的评测记录。"""
import hashlib
import json
import math
import os
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from local_settings import transform

import diagnosis_history
from recommendations import build_recommendations
from project_paths import BACKEND_DIR, FRONTEND_DIR

DATA = Path(os.environ.get("FUND_EVAL_DATA") or Path(os.environ["LOCALAPPDATA"]) / "dsh-fund-agent-eval" / "data")
METRICS = {"task": "任务完成率", "correct": "答案正确性", "reliable": "结果可靠性",
           "tool": "工具调用合理性", "conditions": "查询条件准确性", "process": "执行过程完整性"}
MODEL = "deepseek-v4.1-flash"
ACCOUNT_ENDPOINT = "dsh://deepseek-account/judge"
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_LINE_BYTES = 32 * 1024 * 1024
MAX_CASES = 10_000


class ImportLimitError(ValueError):
    pass


def model_route():
    with db() as con:
        return con.execute("""SELECT mode,account_model,base_url FROM model_route
                              LEFT JOIN model_settings USING(id) WHERE id=1""").fetchone()


def model_id():
    route = model_route()
    return route["account_model"] if route["mode"] == "dsh" else MODEL


def run_model():
    route = model_route()
    return "deepseek-account/" + route["account_model"] if route["mode"] == "dsh" else MODEL


def source_id():
    route = model_route()
    if route["mode"] == "dsh":
        return "deepseek-account"
    base = validate_base(route["base_url"] or "")
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


SOURCE_CHANGED = "本轮模型服务与当前设置不同，或旧轮次缺少服务记录。请在「模型设置」确认服务后，前往轨迹页开始新一轮评测。"


@dataclass(frozen=True)
class CustomCredential:
    endpoint: str
    token: str = field(repr=False)


def api_key():
    with db() as con:
        row = con.execute("""SELECT base_url,secret FROM model_route JOIN model_settings USING(id)
                             WHERE id=1 AND mode='custom'""").fetchone()
    if row is None:
        return None
    endpoint = validate_base(row["base_url"]) + "/chat/completions"
    return CustomCredential(endpoint, transform(row["secret"], False).decode())


def chat_endpoint():
    route = model_route()
    if route["mode"] == "dsh":
        return ACCOUNT_ENDPOINT
    return validate_base(route["base_url"] or "") + "/chat/completions"


def validate_base(value):
    base = value.strip().rstrip("/")
    message = "请在「模型设置」中填写有效的 HTTPS 服务基础地址。"
    try:
        parsed = urlsplit(base)
        port = parsed.port
        valid = parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None
    except ValueError:
        raise ValueError(message) from None
    if not valid or parsed.query or parsed.fragment or any(c.isspace() for c in base):
        raise ValueError(message)
    host = parsed.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    authority = host if port in (None, 443) else f"{host}:{port}"
    return "https://" + authority + parsed.path


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@contextmanager
def db():
    con = sqlite3.connect(DATA / "runs.sqlite3", timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


class MissingRecord(LookupError):
    pass


def require_record(con, sql, args):
    row = con.execute(sql, args).fetchone()
    if row is None:
        raise MissingRecord("没有找到该批次、题目或评测记录")
    return dict(row)


def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS model_settings(id INTEGER PRIMARY KEY CHECK(id=1),base_url TEXT NOT NULL,secret BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS model_route(id INTEGER PRIMARY KEY CHECK(id=1),mode TEXT NOT NULL CHECK(mode IN ('dsh','custom')),account_model TEXT NOT NULL);
        INSERT OR IGNORE INTO model_route VALUES(1,'dsh','deepseek-flash');
        CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,name TEXT,created TEXT,n INTEGER,sha TEXT);
        CREATE INDEX IF NOT EXISTS batches_sha ON batches(sha);
        CREATE TABLE IF NOT EXISTS chat_selection(session TEXT PRIMARY KEY,run TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS chat_selected_run ON chat_selection(run);
        CREATE TABLE IF NOT EXISTS chat_paths(session TEXT,path_key TEXT,batch TEXT NOT NULL,
            PRIMARY KEY(session,path_key));
        CREATE INDEX IF NOT EXISTS paths_by_batch ON chat_paths(batch);
        CREATE TRIGGER IF NOT EXISTS forget_chat_paths AFTER DELETE ON batches
            BEGIN DELETE FROM chat_paths WHERE batch=OLD.id; END;
        CREATE TABLE IF NOT EXISTS pending_file_deletions(batch TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS deleted_run_sources(id TEXT PRIMARY KEY,batch TEXT NOT NULL,created TEXT,model TEXT);
        CREATE TABLE IF NOT EXISTS cases(batch TEXT,id INTEGER,question TEXT,trace_id TEXT,category TEXT,tool TEXT,
            status TEXT,elapsed REAL,tokens INTEGER,pos INTEGER,length INTEGER, PRIMARY KEY(batch,id));
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,batch TEXT,request TEXT,state TEXT,created TEXT,
            started TEXT,finished TEXT,heartbeat TEXT,model TEXT,version TEXT, UNIQUE(batch,request));
        CREATE TRIGGER IF NOT EXISTS forget_chat_selection AFTER DELETE ON runs
            BEGIN DELETE FROM chat_selection WHERE run=OLD.id; END;
        CREATE UNIQUE INDEX IF NOT EXISTS active_run ON runs(batch) WHERE state IN ('queued','running');
        CREATE TABLE IF NOT EXISTS run_requests(scope TEXT,request TEXT,run TEXT NOT NULL,
            PRIMARY KEY(scope,request));
        CREATE INDEX IF NOT EXISTS requests_by_run ON run_requests(run);
        CREATE TRIGGER IF NOT EXISTS forget_run_requests AFTER DELETE ON runs
            BEGIN DELETE FROM run_requests WHERE run=OLD.id; END;
        CREATE TABLE IF NOT EXISTS scores(run TEXT,q INTEGER,metric TEXT,state TEXT,score,reason TEXT,
            steps TEXT, model TEXT,attempts INTEGER DEFAULT 1,PRIMARY KEY(run,q,metric));
        CREATE TABLE IF NOT EXISTS diagnoses(run TEXT,q INTEGER,state TEXT,issues TEXT,error TEXT,
            claim TEXT,started REAL,PRIMARY KEY(run,q));
        CREATE TABLE IF NOT EXISTS judge_responses(run TEXT,q INTEGER,signature TEXT,reply TEXT,
            PRIMARY KEY(run,q,signature));
        CREATE INDEX IF NOT EXISTS response_lookup ON judge_responses(q,signature);
        """)
        con.execute("BEGIN IMMEDIATE")
        diagnosis_history.migrate(con)
        run_columns = {c["name"] for c in con.execute("PRAGMA table_info(runs)")}
        if "source_id" not in run_columns:
            con.execute("ALTER TABLE runs ADD COLUMN source_id TEXT")
            con.execute("UPDATE runs SET source_id='deepseek-account' WHERE model LIKE 'deepseek-account/%'")
        if "incremental" not in run_columns:
            con.execute("ALTER TABLE runs ADD COLUMN incremental INTEGER NOT NULL DEFAULT 0")
        for table in ("scores","diagnoses"):
            if "source_run" not in {c["name"] for c in con.execute(f"PRAGMA table_info({table})")}:
                con.execute(f"ALTER TABLE {table} ADD COLUMN source_run TEXT")
        if "error" not in run_columns:
            con.execute("ALTER TABLE runs ADD COLUMN error TEXT")
        if "retry_version" not in run_columns:
            con.execute("ALTER TABLE runs ADD COLUMN retry_version TEXT")
        if "retry_of" not in run_columns:
            con.execute("ALTER TABLE runs ADD COLUMN retry_of TEXT")
        if "diagnosis_only" not in run_columns:
            con.execute("ALTER TABLE runs ADD COLUMN diagnosis_only INTEGER NOT NULL DEFAULT 0")
        con.execute("""UPDATE runs SET state='diagnosis_failed' WHERE state='complete'
                       AND EXISTS (SELECT 1 FROM diagnoses WHERE run=runs.id AND state='error')""")
        con.execute("DROP INDEX IF EXISTS retry_source")
        con.execute("DROP INDEX IF EXISTS retry_source_model")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS retry_source_route ON runs(retry_of,version,model,source_id) WHERE retry_of IS NOT NULL")
        if "version" not in {c["name"] for c in con.execute("PRAGMA table_info(scores)")}:
            con.execute("ALTER TABLE scores ADD COLUMN version TEXT")
            # 旧系统只允许同版本补评，已有评分可追溯到该轮的创建版本。
            con.execute("""UPDATE scores SET version=(SELECT version FROM runs WHERE id=scores.run)
                           WHERE state!='pending'""")
        con.execute("""UPDATE scores SET score=0
                       WHERE metric IN ('correct','reliable') AND state='skipped'
                       AND ((score IS NULL AND reason LIKE '不适用 · %') OR score='不适用')""")
    remove_cleared_files()


def remove_cleared_files(batch_id=None):
    with db() as con:
        remaining = 0
        pending = (con.execute("SELECT batch FROM pending_file_deletions") if batch_id is None else
                   con.execute("SELECT batch FROM pending_file_deletions WHERE batch=?", (batch_id,)))
        for (batch,) in pending.fetchall():
            # Import assigns a hex UUID to the stored copy. Never use the upload filename.
            if uuid.UUID(batch).hex != batch:
                raise ValueError("无效的批次文件标识")
            try:
                (DATA / (batch + ".jsonl")).unlink(missing_ok=True)
            except OSError:
                remaining += 1
                continue
            con.execute("DELETE FROM pending_file_deletions WHERE batch=?", (batch,))
        return remaining


def clear_batches(expected_ids):
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        ids = {r[0] for r in con.execute("SELECT id FROM batches")}
        if ids != set(expected_ids):
            raise ValueError("批次列表已变化，请刷新后再清空。")
        if con.execute("SELECT 1 FROM runs WHERE state IN ('queued','running') LIMIT 1").fetchone():
            raise ValueError("仍有评测排队或运行中，请在结束后清空。")
        if con.execute("SELECT 1 FROM diagnoses WHERE state='running' LIMIT 1").fetchone():
            raise ValueError("仍有归因进行中，请在结束后清空。")
        con.execute("INSERT INTO pending_file_deletions SELECT id FROM batches")
        con.execute("DELETE FROM diagnoses")
        con.execute("DELETE FROM scores")
        con.execute("DELETE FROM judge_responses")
        con.execute("DELETE FROM deleted_run_sources")
        con.execute("DELETE FROM runs")
        con.execute("DELETE FROM cases")
        con.execute("DELETE FROM batches")
    return {"deleted": len(ids), "pending_files": remove_cleared_files()}


def delete_batch(batch):
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM batches WHERE id=?", (batch,)).fetchone():
            return {"deleted": 0, "pending_files": 0}
        if con.execute("SELECT 1 FROM runs WHERE batch=? AND state IN ('queued','running')", (batch,)).fetchone():
            raise ValueError("该批次正在排队或评测中，请在结束后删除。")
        if con.execute("SELECT 1 FROM diagnoses d JOIN runs r ON d.run=r.id WHERE r.batch=? AND d.state='running'", (batch,)).fetchone():
            raise ValueError("该批次正在归因，请在结束后删除。")
        con.execute("INSERT INTO pending_file_deletions VALUES(?)", (batch,))
        con.execute("DELETE FROM diagnoses WHERE run IN (SELECT id FROM runs WHERE batch=?)", (batch,))
        con.execute("DELETE FROM scores WHERE run IN (SELECT id FROM runs WHERE batch=?)", (batch,))
        con.execute("DELETE FROM judge_responses WHERE run IN (SELECT id FROM runs WHERE batch=?)",(batch,))
        con.execute("DELETE FROM deleted_run_sources WHERE batch=?", (batch,))
        con.execute("DELETE FROM runs WHERE batch=?", (batch,))
        con.execute("DELETE FROM cases WHERE batch=?", (batch,))
        con.execute("DELETE FROM batches WHERE id=?", (batch,))
    return {"deleted": 1, "pending_files": remove_cleared_files(batch)}


class ExistingBatch(Exception):
    """Discard the staged copy after its file handle has closed."""


def import_batch(file, name, expected_sha=None):
    batch = uuid.uuid4().hex
    path = DATA / (batch + ".jsonl")
    rows, seen = [], set()
    sha = hashlib.sha256()
    try:
        with db() as con, path.open("xb") as out:
            con.execute("PRAGMA temp_store=FILE")
            con.execute("CREATE TEMP TABLE import_index AS SELECT * FROM cases WHERE 0")
            for line_no, line in enumerate(iter(lambda: file.readline(MAX_LINE_BYTES + 1), b""), 1):
                pos = out.tell()
                if len(line) > MAX_LINE_BYTES:
                    raise ImportLimitError(f"第 {line_no} 行超过 32 MiB")
                if pos + len(line) > MAX_FILE_BYTES:
                    raise ImportLimitError("轨迹文件超过 256 MiB")
                out.write(line)
                sha.update(line)
                if not line.strip():
                    continue
                if len(seen) >= MAX_CASES:
                    raise ImportLimitError(f"单批最多 {MAX_CASES} 道题")
                try:
                    raw = json.loads(line.decode("utf-8-sig"))
                    q, query = raw["id"], raw["query"]
                    sc = raw["response"]["result"]["structuredContent"]
                    if type(q) is not int or abs(q) > 2**53-1 or q in seen:
                        raise ValueError("题号须为可精确显示且在本批唯一的整数")
                    if not isinstance(query, str) or not query.strip() or not isinstance(sc.get("trace_id"), str) or not sc["trace_id"]:
                        raise ValueError("缺少有效问题或 trace_id")
                    if not isinstance(sc["steps"], list) or any(not isinstance(s, dict) or not isinstance(s.get("stage"), str) for s in sc["steps"]):
                        raise ValueError("步骤须为包含 stage 的数组")
                    elapsed = raw.get("elapsed_ms")
                    if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
                        elapsed = None
                    total = ((sc.get("usage") or {}).get("total_tokens") or {})
                    tokens = total.get("value")
                    if total.get("known") is not True or type(tokens) is not int or not 0 <= tokens < 2**63:
                        tokens = None
                    rows.append((batch,q,query,sc["trace_id"],raw.get("category"),sc.get("tool"),
                                 (sc.get("execution") or {}).get("business_status"),elapsed,tokens,pos,len(line)))
                    if any(v is not None and not isinstance(v,str) for v in rows[-1][4:7]):
                        raise ValueError("类别、工具名或业务状态类型错误")
                    seen.add(q)
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
                    raise ValueError(f"第 {line_no} 行：{exc}") from exc
                if len(rows) >= 128:
                    con.executemany("INSERT INTO import_index VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
                    rows.clear()
            if not seen:
                raise ValueError("文件没有轨迹记录")
            con.executemany("INSERT INTO import_index VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
            con.commit()  # 临时索引已齐备，一次事务发布原文索引和批次。
            if expected_sha is not None:
                if sha.hexdigest() != expected_sha:
                    raise ValueError("附件内容与本次会话的文件指纹不一致，请重新上传。")
                con.execute("BEGIN IMMEDIATE")
                existing = con.execute("SELECT id,n FROM batches WHERE sha=? ORDER BY rowid DESC LIMIT 1",
                                       (expected_sha,)).fetchone()
                if existing:
                    raise ExistingBatch(dict(existing))
            con.execute("INSERT INTO batches VALUES(?,?,?,?,?)",(batch, name, now(), len(seen),sha.hexdigest()))
            con.execute("INSERT INTO cases SELECT * FROM import_index")
    except ExistingBatch as found:
        path.unlink(missing_ok=True)
        return found.args[0]
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"id": batch, "n": len(seen)}


def raw_case(row):
    with (DATA / (row["batch"] + ".jsonl")).open("rb") as stream:
        stream.seek(row["pos"])
        return json.loads(stream.read(row["length"]).decode("utf-8-sig"))


def version():
    h = hashlib.sha256(MODEL.encode("utf-8"))
    modules = ("end_to_end_joint", "trace_joint", "bank_evidence", "eval_worker", "llm_client")
    for module in modules:
        h.update((BACKEND_DIR / (module + ".py")).read_bytes())
    h.update((BACKEND_DIR.parent / "account-bridge.js").read_bytes())
    h.update((FRONTEND_DIR / "trace-criteria.js").read_bytes())
    return h.hexdigest()[:16]


def score_versions(con, run):
    return [dict(version=v, count=n) for v, n in con.execute(
        """SELECT version, COUNT(*) FROM scores WHERE run=? AND state IN ('done','skipped')
           GROUP BY version ORDER BY COUNT(*) DESC, version""", (run,))]


def warn_baseline_versions(con, run):
    # CLI 也可直接读取尚未由工作台执行迁移的旧数据库。
    if not any(row[1] == "version" for row in con.execute("PRAGMA table_info(scores)")):
        print("提示：这份基线缺少逐项版本记录。", file=sys.stderr)
        return
    versions = score_versions(con, run)
    if len(versions) > 1 or any(not row["version"] for row in versions):
        detail = "、".join(f"{row['version'] or '未知'}（{row['count']} 项）" for row in versions)
        print(f"提示：基线未确认使用统一评测版本：{detail}。", file=sys.stderr)


def run_overview(cases, scores, saved_issues):
    by_question = defaultdict(dict)
    for score in scores:
        if score["metric"] in METRICS:
            by_question[score["q"]][score["metric"]] = score

    passed = pending = review = not_applicable = 0
    eligible = set()
    for case in cases:
        q = case["id"]
        ratings = by_question[q].values()
        complete = len(ratings) == len(METRICS) and all(
            rating["state"] in ("done", "skipped") for rating in ratings
        )
        pending += not complete
        review += any(rating["state"] == "done" and rating["score"] == "待核" for rating in ratings)
        not_applicable += any(
            rating["state"] == "skipped" and (
                rating["score"] == "不适用" or (rating["reason"] or "").startswith("不适用")
            ) for rating in ratings
        )
        if complete:
            passed += all(rating["state"] == "done" and rating["score"] == 1 for rating in ratings)
            if any(rating["state"] == "done" and rating["score"] == 0 for rating in ratings):
                eligible.add(q)

    stages = Counter()
    diagnosed = 0
    for question, issues in saved_issues.items():
        if question in eligible:
            question_stages = {issue["stage"] for issue in issues}
            stages.update(question_stages)
            diagnosed += bool(question_stages)

    return {
        "all_pass": {"passed": passed, "total": len(cases), "rate": passed / len(cases) if cases else None, "pending": pending,
                     "review": review, "not_applicable": not_applicable},
        "attribution": {"diagnosed": diagnosed, "eligible": len(eligible),
                        "stages": [{"stage": stage, "count": count}
                                   for stage, count in sorted(stages.items(), key=lambda pair: (-pair[1], pair[0]))]},
    }


def run_summary(run, cases, scores, diagnoses=()):
    titles = ["任务完成率","答案正确性","结果可靠性","工具调用合理性","查询条件准确性","执行过程完整性"]
    definitions = ["有效答案题数 / 本批总题数","有效答案正确题数 / 本批总题数","正确答案可靠题数 / 本批总题数",
                   "工具调用合理题数 / 本批总题数","查询条件准确题数 / 本批总题数","按查询条件执行完整题数 / 本批总题数"]
    n = len(cases)
    rows = []
    for i, key in enumerate(METRICS):
        values = [s for s in scores if s["metric"] == key and s["state"] == "done"]
        covered = sum(s["metric"] == key and s["state"] in ("done","skipped") for s in scores)
        num = sum(s["score"] == 1 for s in values)
        rows.append(dict(group="端到端评测" if i < 3 else "执行轨迹评测",name=titles[i],num=num,den=n,
                         covered=covered, incomplete=covered<n, value=num/n if n and covered==n else None,unit="%",definition=definitions[i]))
    for idx, (field,title,unit,scale) in enumerate([("elapsed","平均耗时","秒",1000),("tokens","平均 token 消耗量","token",1)]):
        values = [c[field] for c in cases if c[field] is not None]
        total = sum(values)/scale
        definition = "耗时合计 / 本批总题数" if field == "elapsed" else "总 token 合计 / 本批总题数"
        if len(values) < n:
            definition += f"（有记录 {len(values)}/{n} 题）"
        rows.insert(3+idx,dict(group="端到端评测",name=title+"（辅助指标）",num=total,den=n,unit=unit,
            covered=len(values),value=total/n if values else None,definition=definition))
    ok = sum(c["status"] == "ok" for c in cases)
    rows.append(dict(group="执行轨迹评测",name="服务业务完成率（辅助指标）",num=ok,den=n,value=ok/n if n else None,
                     unit="%",definition='business_status = "ok" 题数 / 本批总题数'))
    saved_issues = {d["q"]: json.loads(d["issues"] or "[]") for d in diagnoses}
    return {"complete": run["state"]=="complete", "rows":rows,
            "overview": run_overview(cases, scores, saved_issues),
            "recommendations": build_recommendations(saved_issues)}

