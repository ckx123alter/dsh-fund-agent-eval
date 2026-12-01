"""从轨迹中的银行 HTTP 请求和回包摘取业务字段。"""

import json


def pick(mapping, keys):
    return {key: mapping[key] for key in keys if key in mapping}


def parent_selection_queries(steps):
    """只用原轨迹中的父子标识，将 HTTP 步骤关联到唯一的业务查询。"""
    by_id = {}
    for step in steps:
        step_id = step.get("step_id")
        if isinstance(step_id, str) and step_id:
            by_id[step_id] = None if step_id in by_id else step
    parents = {}
    for step in steps:
        parent_id = step.get("parent_step_id")
        if step.get("stage") == "data.http" and isinstance(parent_id, str):
            parent = by_id.get(parent_id)
            if parent and parent.get("stage") == "selection.query":
                parents[step["seq"]] = parent
    return parents


def selection_query_data(step):
    evidence = step.get("evidence")
    query = evidence.get("query") if isinstance(evidence, dict) else None
    if not isinstance(query, dict):
        return {}
    data = pick(evidence, ("missing", "truncated"))
    if isinstance(query.get("input"), dict):
        data["query_input"] = pick(query["input"], ("group", "where", "page", "limit"))
    if isinstance(query.get("output"), dict):
        data["query_output"] = pick(query["output"], ("returned", "raw_count", "total", "incomplete"))
    return data


def decode_body(body):
    if isinstance(body, dict):
        return body, False
    if not isinstance(body, str):
        return {}, True
    try:
        value = json.loads(body)
        return (value if isinstance(value, dict) else {}), False
    except ValueError:
        try:
            from pydantic_core import from_json
            value = from_json(body, allow_partial=True)
            return (value if isinstance(value, dict) else {}), True
        except (ImportError, ValueError, TypeError):
            return {}, True


def bank_evidence(steps, *, requested_fields=()):
    for step in steps:
        if step["stage"] != "data.http":
            continue
        raw = step.get("raw_call", {})
        request, _ = decode_body(raw.get("request", {}).get("body"))
        response, partial = decode_body(raw.get("response", {}).get("body"))
        data = response.get("data") or {}
        bank = {
            "step": step["seq"],
            "request": pick(request, ("indexTypeCode", "filter", "displayFields", "orderBy",
                                      "limit", "pageCount", "pageIndex", "secuCode", "manageCode",
                                      "companyCode", "query", "recallParams")),
            "status": pick(response, ("code", "success")),
            "response_partial": partial,
        }
        if isinstance(data, dict):
            if "indexTypeCode" in request:
                bank["response"] = pick(data, ("total", "records", "size"))
            elif "recallParams" in request:
                bank["response"] = {
                    "total": data.get("total"),
                    "entities": [pick(row.get("source") or {}, (
                        "secucode", "chiname", "chinameabbr", "managername", "managercompany",
                        "personalcode", "companyCode", "investadvisorabbrname", "name", "code",
                    )) for row in data.get("rows") or []],
                }
            elif data.get("list"):
                fund = data["list"][0]
                detail = pick(fund, ("secucode", "nameAbbr", "fundName", "maincode", "startDate",
                                     "listedState", "firstClassType", "size", "sizeReportDate"))
                if "fund.expenses" in requested_fields:
                    detail.update(pick(fund, ("fundExpense",)))
                if "fund.seven_day_annualized_yield" in requested_fields:
                    detail.update(pick(fund, ("singleweekPct",)))
                if "fund.income_per_ten_thousand" in requested_fields:
                    detail.update(pick(fund, ("dailyProfit",)))
                if "fund.unit_nav" in requested_fields:
                    detail.update(pick(fund, ("unitNV", "nvEndDate")))
                detail["managers"] = [pick(manager, ("managerName", "accessionDate", "dimissionDate"))
                                      for manager in fund.get("fundManagerList") or []]
                bank["response_excerpt"] = detail
            else:
                info = data.get("basicInformation") or {}
                bank["response_excerpt"] = pick(info.get("data") or info, (
                    "personalCode", "chineseName", "companySimple", "employmentAll", "manageYears",
                    "companyCode", "companyName", "managerNumber", "fundNumber", "nv",
                ))
                bank["category_counts_and_nav_ratios"] = [
                    pick(row, ("firstClassType", "fundNumber", "nvRatio")) for row in data.get("fundTypeAll") or []
                ]
        yield bank
