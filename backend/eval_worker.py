"""单机 worker。评分与归因流水执行，全部结束后发布批次结果。"""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import time

import end_to_end_joint as joint
import trace_joint as trace
from eval_store import DATA, METRICS, SOURCE_CHANGED, model_id, run_model, source_id, api_key, db, now, raw_case, score_versions, version
from failure_diagnosis import DIAGNOSIS_VERSION, RULES_CHANGED, diagnose_stored
from diagnosis_history import rules_changed
from llm_client import judgment_session, max_concurrency, validate_steps, validator_version

# 与内存中已加载的评分模块对应，避免把磁盘上后改的版本写到旧进程的结果里。
SCORER_VERSION = version()
END_VALIDATORS = validator_version(joint.verdict, validate_steps, joint.judge_once, joint.gated_result, joint.score_case)
TRACE_VALIDATORS = validator_version(trace.parse_condition_judgment, trace.parse_execution_verdict,
                                     validate_steps, trace.unique_keys, trace.has_text, trace.request_once,
                                     trace.score_model_metrics, trace.trace_outcome)


class WorkerStop:
    """仅父进程写入。强杀等待中的子进程不会遗留跨进程条件锁。"""
    def __init__(self, ctx):
        self.flag = ctx.RawValue("b", 0)

    def set(self):
        self.flag.value = 1

    def is_set(self):
        return bool(self.flag.value)

    def wait(self, seconds):
        if not self.is_set():
            time.sleep(seconds)
        return self.is_set()


def save_scores(run, q, results):
    """同一次联合请求得到的两个结果一起提交，避免中断后只留下其中一项。"""
    with db() as con:
        con.execute("DELETE FROM diagnoses WHERE run=? AND q=?",(run,q))
        for metric, v in results.items():
            state, score, reason = v["state"], v.get("score"), v.get("reason", "")
            display = v.get("display") or ("暂不参评" if state == "skipped" and score == "待核" else None)
            if display:
                reason = display + " · " + reason
            model = v.get("model") or v.get("returned_model")
            if not model and state == "done" and metric not in ("task", "tool"):
                model = model_id()
            con.execute("""INSERT INTO scores(run,q,metric,state,score,reason,steps,model,version,source_run)
                        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run,q,metric) DO UPDATE SET
                        state=excluded.state,score=excluded.score,reason=excluded.reason,steps=excluded.steps,
                        model=excluded.model,version=excluded.version,source_run=excluded.source_run,attempts=scores.attempts+1""",
                        (run, q, metric, state, score, reason, json.dumps(v.get("steps", [])), model, SCORER_VERSION,v.get("source_run") or run))
        con.execute("UPDATE runs SET heartbeat=? WHERE id=?",(now(),run))


def trace_result(verdict):
    if verdict["score"] is None:
        return {**verdict, "state": "error"}
    if trace.trace_outcome(verdict) == "不适用":
        return {**verdict, "state": "skipped", "display": "不适用"}
    return {**verdict, "state": "done"}


def score_trace(run, raw, needed, rendered, key, incremental):
    if "tool_call_rationality" in needed:
        save_scores(run, raw["id"], {"tool": trace_result(trace.score_tool(raw))})
    model_metrics = [name for name in trace.EVIDENCE if name in needed]
    if model_metrics:
        payload = trace.prepare_evidence(raw, rendered, model_metrics)
        with judgment_session(run,raw["id"],"trace_joint",incremental,TRACE_VALIDATORS):
            result = trace.score_model_metrics(payload, None, key)
        save_scores(run, raw["id"], {trace.NAMES[n]: trace_result(result[n]) for n in model_metrics})


def score_case(run, case, rendered, key, trace_pool, incremental):
    q = case["id"]
    with db() as con:
        previous = {s["metric"]: dict(s) for s in con.execute(
            "SELECT * FROM scores WHERE run=? AND q=? AND state!='pending'",(run,q))}
    raw = raw_case(case)
    needed = [name for name, metric in trace.NAMES.items() if metric not in previous]
    trace_job = trace_pool.submit(score_trace, run, raw, needed, rendered, key, incremental) if needed else None
    task = previous.get("task")
    if task is None:
        task = joint.score_task(raw)
        save_scores(run, q, {"task": task})
    if "correct" not in previous or "reliable" not in previous:
        with judgment_session(run,q,"end_to_end_joint",incremental,END_VALIDATORS):
            result = joint.score_case(raw, key, task=task, saved_correctness=previous.get("correct"))
        updates = {}
        if "reliable" not in previous:
            updates["reliable"] = result["result_reliability"]
        if "correct" not in previous:
            updates["correct"] = result["answer_correctness"]
        save_scores(run, q, updates)
    if trace_job is not None:
        trace_job.result()


def diagnose_scored_case(run, case, key):
    # 队列只持有题目索引，开始归因时再加载轨迹。
    raw = raw_case(case)
    while diagnose_stored(run, case["id"], raw, key, batch_worker=True)["state"] == "running":
        # 同一题也可以从详情页发起归因。等已有请求落库后再结束本批。
        time.sleep(0.5)


def dispatch_order(con, run):
    if run["diagnosis_only"]:
        return con.execute("SELECT q FROM diagnoses WHERE run=? AND state='queued' ORDER BY q", (run["id"],))
    prior = None
    if not run["incremental"]:
        prior = con.execute("""SELECT p.id FROM runs p JOIN runs current ON current.batch=p.batch
            WHERE current.id=? AND p.state IN ('complete','diagnosis_failed')
              AND (p.created,p.rowid)<(current.created,current.rowid)
            ORDER BY p.created DESC,p.rowid DESC LIMIT 1""", (run["id"],)).fetchone()
    if prior is None:
        return con.execute("SELECT id FROM cases WHERE batch=? ORDER BY id", (run["batch"],))
    # 漏斗传导的零分是 skipped；只有独立零分会产生归因工作。
    return con.execute("""SELECT c.id FROM cases c LEFT JOIN
        (SELECT q,COUNT(*) AS failures FROM scores WHERE run=? AND state='done' AND score=0 GROUP BY q) f
        ON f.q=c.id WHERE c.batch=? ORDER BY COALESCE(f.failures,0) DESC,c.id""", (prior["id"],run["batch"]))


def case_windows(run, size):
    # 只固定题号顺序，原文、偏移及本轮待评状态仍按窗口读取。
    with db() as con:
        ids = [row[0] for row in dispatch_order(con, run)]
    for start in range(0, len(ids), size):
        page = ids[start:start+size]
        placeholders = ",".join("?" for _ in page)
        with db() as con:
            rows = con.execute(f"""SELECT c.batch,c.id,c.pos,c.length, (?=0 AND NOT EXISTS(
                SELECT 1 FROM scores s WHERE s.run=? AND s.q=c.id AND s.metric='conditions' AND s.state!='pending'
                )) AS needs_render FROM cases c WHERE c.batch=? AND c.id IN ({placeholders})""",
                (run["diagnosis_only"],run["id"],run["batch"],*page))
            by_id = {row["id"]: row for row in rows}
        yield [by_id[q] for q in page]


def prepared_cases(run, window):
    for page in case_windows(run,window):
        todo = [case for case in page if case["needs_render"]]
        renders = {}
        if todo:
            try:
                snapshots = [{"定稿":raw_case(c)["response"]["result"]["structuredContent"].get("understanding") or {}} for c in todo]
                values = trace.render_page_conditions(snapshots)
            except Exception as exc:
                values = [exc]*len(todo)
            renders = {c["id"]: value for c,value in zip(todo,values,strict=True)}
        for case in page:
            yield case, renders.get(case["id"])


def process_run(run):
    rid = run["id"]
    key = api_key()
    workers = max_concurrency()
    window = min(32,2*workers)
    cases = iter(prepared_cases(run,window))
    # 归因积压时只排队轻量的文件偏移索引，不持有题目原文或无限提交 future。
    ready = deque()
    scoring, diagnosing = {}, set()
    with (ThreadPoolExecutor(max_workers=workers) as trace_pool,
          ThreadPoolExecutor(max_workers=window) as case_pool,
          ThreadPoolExecutor(max_workers=workers) as diagnosis_pool):
        while True:
            while not run["diagnosis_only"] and len(scoring) < window:
                item = next(cases,None)
                if item is None:
                    break
                case, rendered = item
                future = case_pool.submit(score_case,rid,case,rendered,key,trace_pool,run["incremental"])
                scoring[future] = case
            while len(diagnosing) < workers:
                if run["diagnosis_only"]:
                    item = next(cases,None)
                    if item is None:
                        break
                    case = item[0]
                elif ready:
                    case = ready.popleft()
                else:
                    break
                diagnosing.add(diagnosis_pool.submit(diagnose_scored_case,rid,case,key))
            active = scoring.keys() | diagnosing
            if not active:
                break
            finished, _ = wait(active,return_when=FIRST_COMPLETED)
            for job in finished:
                job.result()
                if job in scoring:
                    ready.append(scoring.pop(job))
                else:
                    diagnosing.remove(job)
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        complete = con.execute("SELECT COUNT(*) FROM scores WHERE run=? AND state IN ('done','skipped')",(rid,)).fetchone()[0]
        expected = con.execute("SELECT n FROM batches WHERE id=?",(run["batch"],)).fetchone()[0] * len(METRICS)
        diagnosis_errors = con.execute("SELECT 1 FROM diagnoses WHERE run=? AND state='error' LIMIT 1",(rid,)).fetchone()
        state = "partial" if complete != expected else "diagnosis_failed" if diagnosis_errors else "complete"
        con.execute("UPDATE runs SET state=?,finished=?,heartbeat=?,error=NULL,diagnosis_only=0 WHERE id=?",
                    (state,now(),now(),rid))


def work(stop):
    # 操作系统在进程退出时释放锁，启动第二个服务也不会重跑同一批。
    with (DATA / "worker.lock").open("a+b") as lock:
        if os.name=="nt":
            import msvcrt
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
                    break
                except PermissionError:
                    if stop.wait(1):
                        return
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if stop.wait(1):
                        return
        with db() as con:
            # 已取得唯一 worker 锁，重启前由批处理持有的归因可以立即接手。
            con.execute("""UPDATE diagnoses SET state='queued', claim=NULL, started=NULL WHERE state='running' AND claim LIKE 'batch:%'
                           AND run IN (SELECT id FROM runs WHERE state='running')""")
            con.execute("UPDATE runs SET state='queued' WHERE state='running'")
        while not stop.is_set():
            with db() as con:
                run = con.execute("SELECT * FROM runs WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
                if run:
                    con.execute("UPDATE runs SET state='running',started=COALESCE(started,?), heartbeat=? WHERE id=?",(now(),now(),run["id"]))
            if not run:
                stop.wait(.4)
                continue
            try:
                with db() as con:
                    previous_versions = score_versions(con, run["id"])
                    if rules_changed(con, run["id"], DIAGNOSIS_VERSION):
                        raise ValueError(RULES_CHANGED)
                if run["model"] != run_model() or run["source_id"] != source_id():
                    raise ValueError(SOURCE_CHANGED)
                if not run["diagnosis_only"] and (run["version"] != SCORER_VERSION or version() != SCORER_VERSION
                        or any(item["version"] != SCORER_VERSION for item in previous_versions)):
                    raise ValueError("评测代码已更新，请重启工作台后点击「重试失败项」。")
                process_run(run)
            except Exception as exc:
                import traceback
                traceback.print_exc()
                with db() as con:
                    con.execute("UPDATE runs SET state='failed',finished=?,error=? WHERE id=?",(now(),str(exc)[:350],run["id"]))

