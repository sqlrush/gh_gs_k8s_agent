"""三级申请的回答区块(判分按这个形态认,改动要同步 IMPL-SPEC 3.2 与证据门的核对)。

### 建议加入白名单的 SQL（申请编号 P-YYYYMMDD-xxxxxx）
**为什么需要**(四条) → **SQL**(只读;{{ }} 为参数)+ sql 代码块 → 参数与执行库、预检 → [处置一行] → **登记语句** + sql 代码块。
处置一行(v1.7.3 rc8,remedy.LINE)只在申请填了 remedy 时出现,单独成段:不在 sql 代码块里,不进「拿到后怎么判断」那一条。
GSDB_WL_PROPOSAL_DML=ledger 时登记语句只写一句「已记入申请清单」;GSDB_WL_PROPOSAL_DISPLAY=ledger 时整块只写编号与用途。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from .remedy import elements_line as remedy_elements
from .remedy import line as remedy_line
from .settings import WlSettings

TITLE = "### 建议加入白名单的 SQL（申请编号 %s）"
TYPE_TEXT = {"Integer": "整数", "String": "字符串", "Boolean": "布尔（true / false）",
             "DateTime": "时间（YYYY-MM-DD HH:MM:SS）", "Timestamp": "时间戳"}
EXEC_TEXT = {"postgres": "postgres", "business": "业务库（按会话的库名切换）"}
# 通过只说明生成得了计划(v1.7.2 rc8 补后半句):EXPLAIN 不执行语句,按对象种类报错这类执行时错误查不出
PRECHECK_TEXT = {"passed": "执行计划校验通过（只校验能生成计划，不保证执行时不报错）", "failed": "执行计划校验未通过",
                 "skipped": "未预检"}
DML_IN_LEDGER = "**登记语句**：已记入申请清单（申请编号 %s），由运维导出后交给 GRMP 团队导入。"


def _one(text: Any) -> str:
    return " ".join(str(text or "").split())


def param_line(params: List[Dict[str, Any]]) -> str:
    if not params:
        return "- 参数：无"
    parts = ["`%s`，%s，%s，例如 `%s`" % (p["name"], TYPE_TEXT.get(p["type"], p["type"]), _one(p["description"]),
                                       p["example"]) for p in params]
    return "- 参数：" + "；".join(parts)


UNCHECKED_TEXT = "；本地列字典（%s）里没找到列 %s，GaussDB 可能不同，请登记前核对"
DECLARED_TEXT = "；列名由提交方声明（%s 不在本地列字典（%s）里，导入前请按产品文档核对）"
DICTIONARY_FALLBACK = "openGauss"


def _names(values: Any) -> str:
    return "、".join(n for n in (_one(c) for c in values or ()) if n)


def precheck_text(pre: Dict[str, Any]) -> str:
    """预检一句。预检没做成、本地列字典里又找不到 SQL 引用的列时,写明是哪几列、请登记前核对;
    带 --columns-checked 交的写成「列名由提交方声明」(v1.7.2 rc7)。"""
    status = pre.get("status", "skipped")
    head = PRECHECK_TEXT.get(status, status)
    detail = _one(pre.get("detail"))
    text = head if (status == "passed" or not detail) else "%s（%s）" % (head, detail)
    source = _one(pre.get("column_dictionary")) or DICTIONARY_FALLBACK
    declared, unchecked = _names(pre.get("declared_columns")), _names(pre.get("unchecked_columns"))
    if declared:
        return text + DECLARED_TEXT % (declared, source)
    return text + (UNCHECKED_TEXT % (source, unchecked) if unchecked else "")


# 三种情形的处置句(v1.7.7):「由谁经审批后人工执行什么」+ 该类变更的风险、回退、复验
# (action_defaults.elements,与 complete 补进处置的同一份措辞),原来只写「先评估……」、没写回退
HANDOFF_FK = "若证实子表缺少以外键列为前导的可用索引，且关联检查确有扫描开销，由 DBA 经审批后在维护窗口人工执行建索引。"
HANDOFF_PERSISTENCE = ("若确认目标为非日志表，还需核实是否发生异常恢复并排除作业清空。若确认数据缺失且上游可重放，"
                       "由业务负责人核对备份、批次与幂等性，经审批后人工执行源头汇总重跑或补数。")
HANDOFF_USABLE = "若确认相关索引不可用且影响执行计划，由 DBA 经审批后在维护窗口人工执行重建。"


def _handoff(p):
    """没有已核准的具体处置语句时，只说明读数确认后的人工处置及其风险、回退、复验。"""
    from ..evidence.action_defaults import elements
    if p.get("remedy") or (p.get("precheck") or {}).get("status") == "failed":
        return ""
    tokens = set(re.findall(r"\b[a-z_]+\b", str(p.get("sql") or "").lower()))
    if {"pg_constraint", "confrelid"} <= tokens and tokens.intersection({"conkey", "contype"}):
        return HANDOFF_FK + elements("建索引")
    if {"relpersistence", "pg_class"} <= tokens:
        return HANDOFF_PERSISTENCE + elements("补数")
    if {"indisusable", "pg_index"} <= tokens:
        return HANDOFF_USABLE + elements("重建索引")
    return ""


def answer_block(p: Dict[str, Any], settings: WlSettings) -> str:
    title = TITLE % p["proposal_id"]
    fix = ["", remedy_line(p["remedy"])] if p.get("remedy") else []
    elements = remedy_elements(p["remedy"]) if p.get("remedy") else ""
    fix += ["", elements] if elements else []       # LINE 后另起一段写风险、回退、复验
    if settings.proposal_display == "ledger":
        return "\n".join(["%s\n\n用途：%s。SQL 与登记语句已记入申请清单，由运维导出后交给 GRMP 团队。" % (
            title, _one(p["purpose"]).rstrip("。"))] + fix) + "\n"
    lines = [title, "", "**为什么需要**",
             "- 现在缺什么：%s" % _one(p["gap"]),
             "- 这条 SQL 能拿到：%s" % _one(p["purpose"]),
             "- 拿到后怎么判断：%s" % _one(p["decides"]),
             "- 对结论的影响：%s" % _one(p["impact"]),
             "", "**SQL**（只读；`{{ }}` 为参数）", "```sql", p["sql"].rstrip(), "```",
             param_line(p["params"]),
             "- 执行库：%s；预检：%s" % (EXEC_TEXT.get(p["exec_db"], p["exec_db"]), precheck_text(p["precheck"]))]
    if p.get("import_hint"):
        lines.append("- 也可以：%s" % _one(p["import_hint"]))
    handoff = _handoff(p)
    if handoff:
        lines += ["", handoff]
    lines += fix + [""]
    if settings.proposal_dml == "ledger":
        lines.append(DML_IN_LEDGER % p["proposal_id"])
    else:
        lines += ["**登记语句**（交给 GRMP 团队导入白名单；导入后再问同一问题即可自动使用）", "```sql", p["dml"], "```"]
    return "\n".join(lines) + "\n"
