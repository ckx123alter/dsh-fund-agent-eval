"""Select review actions from saved attribution evidence, without rescoring a run."""
import re
from collections import defaultdict


# Match within the diagnosed stage. Unrecognized wording gets a stage-level review.
SPECIFIC = {
    "意图理解": [
        (r"名称关键词|名称过滤|绑定为基金概念|代理阈值|固定代理|窄化为|代理条件",
         ("核对筛选条件的字段映射",
          "在条件改写时保留用户原词、目标字段和比较口径。使用近似字段前，先确认两者是否等价。",
          "用原问法和同义问法各跑一次，逐项核对定稿字段、范围和阈值，确认没有引入用户未要求的限制。")),
    ],
    "任务规划": [
        (r"未安排[^。；]{0,70}(?:去重|合并|补足)|未把[^。；]{0,55}(?:去重|只留一次)[^。；]{0,35}落实",
         ("把产品去重和名额补足写进计划",
          "当用户按产品计数时，在截取前几名之前先合并同一产品的份额；候选不足时继续取数或说明缺口。",
          "选用含同产品不同份额的记录，按产品重新计数，核对最终名单的数量、排序和重复项。")),
    ],
    "结果生成": [
        (r"未注明[^。；]{0,24}(?:占比|分母|周期)|未说明[^。；]{0,25}(?:净值|分母)|未标注计费周期",
         ("在数值旁写清统计口径",
          "生成比例或费率时，把回包中的分母、单位或计费周期与数值一起带到答案中。",
          "固定原始回包重新生成答复，逐项检查读者能否从答案中判断比例的分母或费率的适用周期。")),
    ],
}

BY_STAGE = {
    "意图理解": ("核对用户约束在改写时的变化", "逐项对照原问和定稿中的对象、条件及交付要求，修正归因指出的首个偏差。",
             "用原问题复测，检查被遗漏、替换或额外加入的条件是否已经纠正。"),
    "任务规划": ("核对必要操作是否进入执行计划", "把归因中遗漏的操作写入计划，并说明执行顺序和完成条件。",
             "逐步对照定稿和执行记录，确认每项必要操作都已执行，其结果已用于最终交付。"),
    "工具调用": ("校准工具选择", "核对所需数据与候选工具的能力范围，调整造成误选的路由条件。",
             "复测原题和一条容易混淆的相邻任务，检查各自选择的工具能否提供所需数据。"),
    "数据查询": ("核对计划与实际取数的差异", "定位归因指出的请求或回包，对照计划检查实际参数、命中对象及数据缺口。",
             "用相同条件核对请求、回包和最终采用的数据；查不到时应明确记录缺失项。"),
    "结果生成": ("让答案逐项对应证据和交付要求", "在组装答案时，为每项结论核对对应的回包字段，并补齐原问要求的说明。",
             "固定已有回包重新生成答复，检查原归因指出的错项、漏项或误导性表述是否消失。"),
}


# The type, rather than the wording of the reason, identifies a current recommendation.
TYPE_ACTIONS = {
    "意图理解": {
        "对象或类别理解错误": ("核实对象和产品类别", "在改写前先确认名称、代码和类别。", "对照用户原问逐项核验定稿中的对象与类别。"),
        "明确约束遗漏": ("保留明确约束", "将用户给出的限制写入定稿，记录无法落实的条件。", "逐条比对原问中的硬约束和定稿。"),
        "筛选条件映射错误": SPECIFIC["意图理解"][0][1],
        "擅自增加限制": ("移除额外限制", "检查改写新增的阈值和筛选条件，只保留有依据的约束。", "用原问复测，检查合格候选是否被额外过滤。"),
        "交付要求理解有误": ("核对交付要求", "在定稿中明确要回答的问题、比较对象和交付形式。", "逐项检查定稿能否覆盖用户要求的输出。"),
    },
    "任务规划": {
        "必要操作遗漏": BY_STAGE["任务规划"],
        "多条件或分组任务拆解不全": ("补齐分组和分支", "为定稿中的每组对象和组合条件安排操作。", "逐组对照计划，核验每个分支都有产出。"),
        "操作顺序或依赖错误": ("调整执行顺序", "标明每个操作需要的上游输出，再安排执行顺序。", "检查各步使用的数据是否已在前一步取得。"),
        "去重、配额或补足策略错误": ("明确去重和配额策略", "按用户指定的计数对象安排去重、截取和补足。", "逐组重算去重后的数量、排序和缺口。"),
    },
    "工具调用": {"外层工具选择错误": BY_STAGE["工具调用"]},
    "数据查询": {
        "查询对象未定位或定位错误": ("核对实际查询对象", "核验候选的名称、代码与份额；有歧义时保留待确认项。", "检查最终请求和回包是否指向同一目标。"),
        "请求参数、字段或时点错误": ("校正实际请求参数", "逐项比对计划与发出的字段、条件和时点。", "用相同要求复查请求和回包的统计范围。"),
        "必要数据未取回或指标口径未确认": ("补齐必要数据与口径", "核实所需字段的定义和可用性，记录数据缺口。", "复查必要字段是否有可用回包或清楚的缺失说明。"),
        "已规划的筛选、去重或核验未执行": ("落实计划中的筛选和核验", "对照计划检查操作是否实际执行，结果是否传给下游。", "逐项核对执行记录并复算最终候选。"),
    },
    "结果生成": {
        "已有数据但漏答": ("补齐已能回答的内容", "逐项对照交付要求和已有回包，补上漏答的部分。", "固定回包重新生成，检查遗漏是否消失。"),
        "数值抄录、计算或对象对应错误": ("核验数值和对象", "逐项绑定对象与原始字段，检查换算和计算过程。", "用原始回包复算并核对答案中每项数据。"),
        "单位、分母或周期交代不清": SPECIFIC["结果生成"][0][1],
        "结论与证据不符": ("核对结论的证据", "为重要结论关联对应数据，修正与回包矛盾的推断。", "逐条验证结论能否从给定证据推出。"),
        "对确定性表述失当": ("区分已证实和待确认的内容", "依据数据覆盖范围调整断言和保留说明。", "复核答案是否把已知写成未知，或把推测写成事实。"),
    },
}


def build_recommendations(saved_issues):
    """Group evidence by stage and action, counting each question once per action."""
    groups = {}
    unresolved = set()
    unclassified = []
    for question, issues in sorted(saved_issues.items()):
        for issue in issues:
            stage = issue["stage"]
            if stage not in BY_STAGE:
                unresolved.add(question)
                continue
            issue_type = issue.get("issue_type")
            reason = issue.get("reason") or ""
            if issue_type:
                action = TYPE_ACTIONS[stage].get(issue_type)
                if action is None:
                    unclassified.append(dict(stage=stage, question=question, reason=reason))
                    continue
                actions = [action]
            else:
                actions = [action for pattern, action in SPECIFIC.get(stage, ()) if re.search(pattern, reason)]
            stage_group = groups.setdefault(stage, defaultdict(set))
            for action in actions or [BY_STAGE[stage]]:
                stage_group[(issue_type or "", action)].add(question)

    result = []
    for stage in BY_STAGE:
        if stage not in groups:
            continue
        actions = []
        for (issue_type, (title, change, check)), questions in sorted(
                groups[stage].items(), key=lambda item: (-len(item[1]), min(item[1]), item[0])):
            actions.append(dict(issue_type=issue_type, title=title, change=change, check=check, questions=sorted(questions)))
        result.append(dict(stage=stage, actions=actions))
    return {"groups": result, "unresolved": sorted(unresolved), "unclassified": unclassified}
