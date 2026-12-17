"""三级申请的回答区块(判分按这个形态认,改动要同步 IMPL-SPEC 3.2 与证据门的核对)。

### 建议加入白名单的 SQL（申请编号 P-YYYYMMDD-xxxxxx）
**为什么需要**(四条) → **SQL**(只读;{{ }} 为参数)+ sql 代码块 → 参数与执行库、预检 → **登记语句** + sql 代码块。
GSDB_WL_PROPOSAL_DML=ledger 时登记语句只写一句「已记入申请清单」;GSDB_WL_PROPOSAL_DISPLAY=ledger 时整块只写编号与用途。
"""
from __future__ import annotations

from typing import Any, Dict, List

from .settings import WlSettings

TITLE = "### 建议加入白名单的 SQL（申请编号 %s）"
TYPE_TEXT = {"Integer": "整数", "String": "字符串", "Boolean": "布尔（true / false）",
             "DateTime": "时间（YYYY-MM-DD HH:MM:SS）", "Timestamp": "时间戳"}
EXEC_TEXT = {"postgres": "postgres", "business": "业务库（按会话的库名切换）"}
PRECHECK_TEXT = {"passed": "执行计划校验通过", "failed": "执行计划校验未通过", "skipped": "未预检"}
DML_IN_LEDGER = "**登记语句**：已记入申请清单（申请编号 %s），由运维导出后交给 GRMP 团队导入。"


def _one(text: Any) -> str:
    return " ".join(str(text or "").split())


def param_line(params: List[Dict[str, Any]]) -> str:
    if not params:
        return "- 参数：无"
    parts = ["`%s`，%s，%s，例如 `%s`" % (p["name"], TYPE_TEXT.get(p["type"], p["type"]), _one(p["description"]),
                                       p["example"]) for p in params]
    return "- 参数：" + "；".join(parts)


def precheck_text(pre: Dict[str, str]) -> str:
    status = pre.get("status", "skipped")
    head = PRECHECK_TEXT.get(status, status)
    detail = _one(pre.get("detail"))
    return head if (status == "passed" or not detail) else "%s（%s）" % (head, detail)


def answer_block(p: Dict[str, Any], settings: WlSettings) -> str:
    title = TITLE % p["proposal_id"]
    if settings.proposal_display == "ledger":
        return "%s\n\n用途：%s。SQL 与登记语句已记入申请清单，由运维导出后交给 GRMP 团队。\n" % (title, _one(p["purpose"]).rstrip("。"))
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
    lines.append("")
    if settings.proposal_dml == "ledger":
        lines.append(DML_IN_LEDGER % p["proposal_id"])
    else:
        lines += ["**登记语句**（交给 GRMP 团队导入白名单；导入后再问同一问题即可自动使用）", "```sql", p["dml"], "```"]
    return "\n".join(lines) + "\n"
