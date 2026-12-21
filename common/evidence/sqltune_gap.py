"""退回提示点名「对该语句跑 gaussdb-sqltune」(v1.7.3 rc9,诊断脚本 _return_judgment 用)。

**为什么要有。** 根因对象是一条语句、台账里只有它的 Top SQL 增量(次数、单次耗时、CPU),没有它的执行计划或调优记录时,
证据门退回只说「可改交 potential」,模型常直接改交潜在根因,语句为什么变慢(计划、条件、统计信息)一条都没取。
这时把「对该语句跑 gaussdb-sqltune」当作缺的那一条点名,改交潜在根因写成照做后仍取不到时的条件句
(与 proof_combo.proof_gap 同一套排法:缺口在前、条件句在后,最后一次机会用「先取数再提交」那句)。

**只在这几样都成立时给。** primary_object 是语句号(sql_id= 写法,或台账里语句级记录的对象就是这个号);台账里
没有这条语句的计划或调优条目;离收尾还够跑一次调优再提交一次(重试窗口外加 SQLTUNE_SECONDS)。纯函数,只用标准库。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional, Sequence

from .proof_combo import ProofGap

SQLTUNE_SECONDS = 20.0       # 跑一次 gaussdb-sqltune 并记账大约要的秒数(回放实测 10–20 秒)
SQLTUNE_GAP_HINT = ("根因对象是语句 %s，台账里还没有这条语句的执行计划或调优记录，说不清它为什么变慢。"
                    "下一步：用 `record … -- gaussdb-sqltune %s` 取它的执行计划、计划风险与统计信息，记进台账后再提交。")

_SQL_ID = re.compile(r"^(?:(?:unique_)?sql_id\s*[=:：]?\s*)?(\d{6,})$", re.I)
_PREFIXED = re.compile(r"^(?:unique_)?sql_id\b", re.I)
_STATEMENT_SOURCE = re.compile(r"topsql|slowsql|sqltune|sqlfetch|statement|wdr", re.I)
_PLAN_SOURCE = re.compile(r"sqltune|explain", re.I)


def _objects(item: Any) -> Sequence[str]:
    return [str(o).strip() for o in getattr(item, "objects", ()) or ()]


def _measured(items: Iterable[Any]) -> Iterable[Any]:
    return (it for it in items if getattr(it, "kind", "") == "measured")


def _statement_rows(items: Sequence[Any], sql_id: str) -> Sequence[Any]:
    """对象里有这个语句号的语句级记录(来源是 Top SQL / 慢 SQL / 调优 / WDR 这类,或类别写着 SQL)。"""
    return [it for it in _measured(items) if sql_id in _objects(it)
            and (_STATEMENT_SOURCE.search(str(getattr(it, "source", "") or ""))
                 or "SQL" in str(getattr(it, "category", "") or ""))]


def _has_plan(items: Sequence[Any], sql_id: str) -> bool:
    return any(sql_id in _objects(it) and (_PLAN_SOURCE.search(str(getattr(it, "source", "") or ""))
                                           or "计划" in str(getattr(it, "category", "") or ""))
               for it in _measured(items))


def unplanned_statement(items: Sequence[Any], primary: Sequence[str]) -> Optional[str]:
    """primary_object 里第一个还没有计划或调优条目的语句号;没有时为 None。"""
    for obj in primary:
        found = _SQL_ID.match(str(obj or "").strip())
        if not found:
            continue
        sql_id = found.group(1)
        named = bool(_PREFIXED.match(str(obj).strip())) or bool(_statement_rows(items, sql_id))
        if named and not _has_plan(items, sql_id):
            return sql_id
    return None


def gap(ledger: Any, primary: Sequence[str], seconds_left: float, window: float) -> Optional[ProofGap]:
    """够时间时点名对这条语句跑调优;否则 None(调用方照旧只给改交潜在根因的说明)。"""
    if seconds_left < window + SQLTUNE_SECONDS:
        return None
    items = list(getattr(ledger, "items", ()) or ())
    sql_id = unplanned_statement(items, primary)
    if sql_id is None:
        return None
    rows = tuple(_statement_rows(items, sql_id)[:1])
    return ProofGap((SQLTUNE_GAP_HINT % (sql_id, sql_id),), rows)
