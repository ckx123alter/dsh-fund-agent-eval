"""Build a self-contained Word report from one saved evaluation snapshot."""
import json
import re
from collections import defaultdict
from datetime import datetime
from io import BytesIO

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from fastapi import HTTPException

from eval_store import METRICS, db, run_summary
from report_chart import add_attribution_chart, add_bar_chart


def clean(value):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(value or ""))


def read_report(run):
    with db() as con:
        con.execute("BEGIN")
        info = con.execute("""SELECT r.*, b.name AS filename FROM runs r
                              JOIN batches b ON b.id=r.batch WHERE r.id=?""", (run,)).fetchone()
        if info is None:
            raise HTTPException(404, "找不到这次评测记录")
        if info["state"] in ("queued", "running"):
            raise HTTPException(409, "本轮评测正在进行，请在结束后下载报告")
        cases = con.execute("SELECT id,question,elapsed,tokens,status FROM cases WHERE batch=? ORDER BY id",
                            (info["batch"],)).fetchall()
        scores = con.execute("SELECT q,metric,state,score,reason FROM scores WHERE run=?", (run,)).fetchall()
        diagnoses = con.execute("SELECT q,state,issues,error FROM diagnoses WHERE run=?", (run,)).fetchall()
    stats = run_summary(info, cases, scores, [d for d in diagnoses if d["state"] == "done"])
    ratings = defaultdict(dict)
    for score in scores:
        ratings[score["q"]][score["metric"]] = score
    return info, cases, ratings, {d["q"]: d for d in diagnoses}, stats


def score_text(score):
    if score is None:
        return "待处理"
    if score["state"] == "skipped":
        if score["score"] == 0:
            return "0"
        return "暂不参评" if (score["reason"] or "").startswith("暂不参评") else "不适用"
    if score["state"] == "done":
        return str(score["score"])
    return {"error": "调用失败", "blocked": "受阻"}.get(score["state"], "待处理")


def write_details(doc, cases, ratings, diagnoses):
    saved_issues = {q: json.loads(d["issues"] or "[]") for q, d in diagnoses.items() if d["state"] == "done"}
    bookmarks = {c["id"]: i for i, c in enumerate(cases, 1) if saved_issues.get(c["id"])}
    section = doc.add_section(WD_SECTION.NEW_PAGE)
    section.orientation = WD_ORIENT.LANDSCAPE
    section.page_width, section.page_height = Inches(11), Inches(8.5)
    doc.add_heading("逐题得分", 1)
    guide = "1 表示通过，0 表示未通过。待核、待处理和不适用等状态按原评测结果列出。"
    doc.add_paragraph(guide + ("带下划线的题号可跳转至该题归因。" if bookmarks else ""))
    table = doc.add_table(rows=0, cols=2 + len(METRICS))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    widths = [0.45, 2.13] + [1.07] * len(METRICS)
    for col, width in zip(table.columns, widths):
        col.width = Inches(width)

    def row(values, header=False, bookmark=None):
        tr = table.add_row()
        if header:
            tr._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for column, (cell, value, width) in enumerate(zip(tr.cells, values, widths)):
            cell.width = Inches(width)
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.space_before = Pt(3)
            r = p.add_run(clean(value))
            r.font.size = Pt(10)
            r.bold = header
            if column == 0 and bookmark is not None:
                link = OxmlElement("w:hyperlink")
                link.set(qn("w:anchor"), f"Diagnosis_{bookmark}")
                r.underline = True
                r.font.color.rgb = RGBColor.from_string("216760")
                link.append(r._r)
                p._p.append(link)
            if header:
                shading = OxmlElement("w:shd")
                shading.set(qn("w:fill"), "DDEBF0")
                cell._tc.get_or_add_tcPr().append(shading)
    row(["题号", "问题", *METRICS.values()], header=True)
    for case in cases:
        q = case["id"]
        row([str(q), case["question"], *(score_text(ratings[q].get(key)) for key in METRICS)],
            bookmark=bookmarks.get(q))

    doc.add_heading("逐题失败归因", 1)
    listed = 0
    for case in cases:
        q = case["id"]
        diagnosis = diagnoses.get(q)
        issues = saved_issues.get(q, [])
        failed = any(r["state"] == "done" and r["score"] == 0 for r in ratings[q].values())
        if not issues and not failed and not (diagnosis and diagnosis["state"] == "error"):
            continue
        listed += 1
        heading = doc.add_heading(f"第 {q} 题　{clean(case['question'])}", 2)
        if issues:
            bookmark = bookmarks[q]
            start = OxmlElement("w:bookmarkStart")
            start.set(qn("w:id"), str(bookmark))
            start.set(qn("w:name"), f"Diagnosis_{bookmark}")
            heading.runs[0]._r.addprevious(start)
            end = OxmlElement("w:bookmarkEnd")
            end.set(qn("w:id"), str(bookmark))
            heading._p.append(end)
        if not issues:
            error = diagnosis["error"] if diagnosis and diagnosis["state"] == "error" else ""
            doc.add_paragraph(clean(error) if error else "尚无已保存的归因。")
        for issue in issues:
            p = doc.add_paragraph()
            p.paragraph_format.keep_with_next = True
            p.add_run(clean(issue["stage"]) + "　").bold = True
            p.add_run(clean(issue["reason"]))
            metrics = [METRICS.get(m, m) for m in issue.get("affected_metrics", [])]
            steps = "、".join(str(s) for s in issue.get("steps", []))
            doc.add_paragraph(clean("涉及指标：" + "、".join(metrics) + ("　证据步骤：" + steps if steps else "")))
    if not listed:
        doc.add_paragraph("本轮没有已记录的失败归因。")


def build_report(run):
    info, cases, ratings, diagnoses, stats = read_report(run)
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = Inches(1)
    section.top_margin = section.bottom_margin = Inches(0.8)
    normal = doc.styles["Normal"].paragraph_format
    normal.space_after, normal.line_spacing = Pt(4), 1.05
    for key, size in [("Normal", 11), ("Title", 20), ("Heading 1", 15), ("Heading 2", 12)]:
        style = doc.styles[key]
        style.font.name = "Times New Roman"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string("183548")
        fonts = style.element.get_or_add_rPr().rFonts
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme"):
            fonts.attrib.pop(qn("w:" + attribute), None)
        fonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        if key != "Normal":
            style.paragraph_format.space_before = Pt(9)
            style.paragraph_format.space_after = Pt(3)
    for border in doc.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom"):
        border.set(qn("w:val"), "nil")
    stamp = datetime.fromisoformat(info["created"]).astimezone()
    doc.core_properties.title = "基金问答 Agent 评测报告"
    doc.add_heading(doc.core_properties.title, 0)
    doc.add_paragraph(clean(info["filename"]))
    doc.add_paragraph(f"评测时间　{stamp:%Y-%m-%d %H:%M:%S %z}　　模型　{clean(info['model'])}")
    doc.add_heading("评测概览", 1)
    passed = stats["overview"]["all_pass"]
    rate = f"{passed['passed'] / passed['total']:.1%}" if passed["total"] else "无可统计题目"
    doc.add_paragraph(f"六项全部通过 {passed['passed']} / {passed['total']} 题（{rate}）。"
                      f"待补评 {passed['pending']} 题，含待核指标 {passed['review']} 题。")
    errors = sum(d["state"] == "error" for d in diagnoses.values())
    if info["state"] != "complete" or errors:
        state = {"partial": "评分部分失败", "failed": "运行失败", "diagnosis_failed": "评分完成，归因失败"}.get(info["state"], info["state"])
        doc.add_paragraph(f"轮次状态：{state}。归因失败 {errors} 题。{clean(info['error'])}")
    doc.add_heading("六项指标", 1)
    rows = {r["name"]: r for r in stats["rows"]}
    points = [(label, rows[label]["value"]) for label in METRICS.values()]
    add_bar_chart(doc, points, "通过率", percent=True)
    incomplete = [label for label, value in points if value is None]
    doc.add_paragraph("各项通过题数占本批总题数的比例。" +
                      (" 尚无完整结果：" + "、".join(incomplete) + "。" if incomplete else ""))
    doc.add_heading("失败归因分布", 1)
    attr = stats["overview"]["attribution"]
    if attr["stages"]:
        add_attribution_chart(doc, attr["stages"])
    else:
        doc.add_paragraph("暂无可统计的归因环节。")
    total = sum(stage["count"] for stage in attr["stages"])
    note = f"{attr['diagnosed']} 道题已完成归因，共计 {total} 次。"
    if total:
        note += "各环节占比按归因次数计算，同题同环节计一次。"
    pending = attr["eligible"] - attr["diagnosed"]
    if pending:
        note += f"另有 {pending} 道题待归因。"
    doc.add_paragraph(note)
    write_details(doc, cases, ratings, diagnoses)
    output = BytesIO()
    doc.save(output)
    trace_name = re.sub(r"\.jsonl\Z", "", info["filename"], flags=re.IGNORECASE)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", trace_name).rstrip(" .")[:65]
    filename = f"评测报告_{stem}_{stamp:%Y%m%d_%H%M%S}.docx"
    return filename, output.getvalue()
