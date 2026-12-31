"""目标库与取数库不同时,按 SQL 历史里的真实执行计划做调优分析。

2026-11-06 本行「部分 SQL 无法调优」:SQL 的表在业务库,中间件按实例 IP 固定连 postgres,现取执行计划找不到对象。
SQL 历史(statement_history)只在系统库里有数据、覆盖实例上全部库(openGauss 5.0.3 实测),取数库是 postgres 时正好取得到:
用当时真实执行的计划,加上计划规则(evidence.scan_plan、planrules.root_causes)出一份分析。
没有现场取计划、没有表与索引统计、索引建议未在目标库实测验证 —— 报告开头写明,不冒充完整调优。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import replace
import json
from types import SimpleNamespace
from typing import Optional

import evidence
import planrules
from sqlfetch import sql_fetch

from common import access
from common import plankind
from common import sql_execution

PLAN_SCRIPT = "explain.plan_from_history"     # 已在白名单(20261022 增量),explain 按 id 看历史计划用的同一条
_MARK = {"warn": "🟠", "info": "ℹ️"}


def _clean_plan_row(row: dict) -> Optional[dict]:
    plan = sql_execution.strip_datanode_header(str(row.get("query_plan") or ""))
    if not plan:
        return None
    rec = dict(row)
    rec["query_plan"] = plan
    return rec


def recorded_bundle(runner, sql_id: str, db_name: str = "") -> tuple[Optional[sql_execution.SqlExecutionBundle], Optional[dict]]:
    """拉取 SQL 历史候选并通过 sql_execution 选出峰值及对照执行(最多 5 次执行 / 2 份计划)。"""
    try:
        rows = runner.run(PLAN_SCRIPT, {"sid": int(sql_id)})
    except (access.QueryError, ValueError):
        return None, None
    if not rows:
        return None, None

    target_db = str(db_name or "").strip()
    row_dbs = {str(r.get("db_name") or "").strip() for r in rows if str(r.get("db_name") or "").strip()}
    filter_db = target_db if (target_db and target_db in row_dbs) else ""

    bundle = sql_execution.select_executions(
        rows,
        sql_id=str(sql_id),
        db_name=filter_db,
        max_executions=5,
        max_plans=2,
        source="explain.plan_from_history",
        limit_hit=(len(rows) >= 8),
    )
    if target_db and row_dbs and target_db not in row_dbs:
        scope_note = f"目标库「{target_db}」未匹配到该 sql_id 的历史行，已保留跨库记录({', '.join(sorted(row_dbs))})供对照"
        cov = replace(bundle.coverage, reason=(bundle.coverage.reason + "；" if bundle.coverage.reason else "") + scope_note)
        bundle = replace(bundle, coverage=cov, gaps=bundle.gaps + (scope_note,))

    rec_by_key = {}
    fallback = None
    for idx, row in enumerate(rows):
        cleaned = _clean_plan_row(row)
        if cleaned is None:
            continue
        if fallback is None:
            fallback = cleaned
        norm = sql_execution.normalize_history_row(row, sql_id=str(sql_id), source="explain.plan_from_history")
        key = norm.execution_key if (norm.raw_start or norm.session_id) else f"{norm.execution_key}#row{idx}"
        rec_by_key.setdefault(key, cleaned)

    chosen = None
    for item in bundle.executions:
        if item.plan_reference == sql_execution.PLAN_REF_SAME and item.execution_key in rec_by_key:
            chosen = rec_by_key[item.execution_key]
            break
    return bundle, (chosen or fallback)


def recorded_plan(runner, sql_id: str, db_name: str = "") -> Optional[dict]:
    """SQL 历史里选优后的真实执行计划(优先峰值);没有记下(或脚本没登记)时 None。"""
    _, rec = recorded_bundle(runner, sql_id, db_name=db_name)
    return rec


def findings(sql: str, plan: str, schema: str) -> list:
    """计划规则:根因规则(NOT IN、相关子查询、索引列套函数、LIKE)+ 通用的计划扫描。没有目录证据,索引类规则自然不命中。"""
    ev = SimpleNamespace(plan=plan, sql=sql, indexes=(), columns=(), schema=schema)
    return list(planrules.root_causes(ev, original_sql=sql)) + list(evidence.scan_plan(plan))


def render(sql_id: str, sql: str, rec: dict, conn, found: list, bundle=None) -> str:
    target, src = conn.database, conn.exec_database
    out = ["# SQL 调优(按执行历史)— sql_id %s" % sql_id, "",
           "> **要诊断的库「%s」与取数的库「%s」不同**:中间件按实例 IP 固定连「%s」,现取执行计划找不到「%s」里的表。"
           "本报告依据 SQL 历史里记下的**当时真实执行的计划**分析;没有现场取计划、没有读表与索引统计,"
           "索引建议未在目标库实测验证，落地前由 DBA 在「%s」上核对。" % (target, src, src, target, target),
           "", "## SQL", "", "```sql", sql.strip(), "```", "",
           "## 当时真实执行的计划", "",
           plankind.line(plankind.ACTUAL_HISTORY),     # 计划性质(2026-12-01 v1.5.6,各技能同一个写法;行尾换行 = 与下一段隔一空行)
           "%s 那次执行,耗时 %s ms,返回 %s 行。" % (rec.get("start_time") or "?",
                                                rec.get("db_time_ms") or rec.get("elapsed_ms") or "?",
                                                rec.get("n_returned_rows") if rec.get("n_returned_rows") not in (None, "") else "?"),
           "", "```", rec["query_plan"], "```", "", "## 计划里看到的问题", ""]
    if found:
        for f in found:
            out.append("- %s **%s**:%s" % (_MARK.get(f.severity, "•"), f.kind, f.detail))
            if f.advice:
                out.append("  - 建议:%s" % f.advice)
    else:
        out.append("计划规则没有命中。结合上面的计划看:哪一步实际行数最多、耗时最长,那一步的访问方式(全表扫描、"
                   "嵌套循环里的重复扫描、排序或哈希落盘)就是要改的地方。")
    if bundle is not None and bundle.executions:
        out.append("")
        out.append(sql_execution.render_bundle_markdown(bundle).rstrip("\n"))
    return "\n".join(out) + "\n"


def report(runner, sql_id: str, conn, fmt: str = "markdown") -> str:
    """能出就返回报告正文;SQL 文本或历史计划取不到时返回空串,由调用方照旧报原因。"""
    try:
        fr = sql_fetch(runner, sql_id)
    except (access.QueryError, ValueError):
        return ""
    bundle, rec = recorded_bundle(runner, sql_id, db_name=getattr(conn, "database", "") or "")
    if rec is None or not (fr.sql or "").strip():
        return ""
    found = findings(fr.sql, rec["query_plan"], fr.schema or "")
    if fmt == "json":
        payload = {
            "mode": "history",
            "sql_id": sql_id,
            "sql": fr.sql,
            "plan": rec["query_plan"],
            "target_database": conn.database,
            "exec_database": conn.exec_database,
            "executed_at": rec.get("start_time"),
            "db_time_ms": rec.get("db_time_ms"),
            "elapsed_ms": rec.get("elapsed_ms"),
            "findings": [f.__dict__ for f in found],
            "plan_nodes": [n.to_dict() for n in sql_execution.parse_plan_nodes(rec["query_plan"])],
        }
        if bundle is not None:
            payload["db_name"] = bundle.db_name
            payload["executions"] = [e.to_dict() for e in bundle.executions]
            payload["detailed_plan_keys"] = list(bundle.detailed_plan_keys)
            payload["coverage"] = bundle.coverage.to_dict()
            payload["gaps"] = list(bundle.gaps)
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return render(sql_id, fr.sql, rec, conn, found, bundle=bundle)
