"""gaussdb-memanalyze 的 --format json → 台账条目(snapshot / history / watch 同一形状:dims + findings)。

时间口径:
- snapshot / watch:此刻。JSON 里没有取数时刻,ts 留空(不编),scope 写明是实时快照。
- history:「时段内…」维度用所问时段(window.begin – end);按分钟的活跃会话逐分钟一条(只有 HH:MM,
  按时段起点补日期,跨零点记下一天);L1 实例内存、L6 配置面是此刻的值。
- SQL 执行历史类的行(L4 SQL、时段内语句的内存)按行里的「开始时间」。
内存大小原样(「12.34 GB」不换算);技能在列名里标「推断」的列记成 inferred(base.INFERRED_MARK)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from . import dims
from .base import RowScope, Scope, TableSpec, at_scope, complete_minute, window_scope
from .dims import DimsRules

SKILL = "gaussdb-memanalyze"
ROW_LIMIT = dims.FALLBACK_ROW_LIMIT
WINDOW_PREFIX = "时段内"               # history 模式里按所问时段统计的维度,名字以它开头
NOW_DIMS = frozenset({"L1 实例内存", "L6 配置面"})
HISTORY_DIMS = frozenset({"L4 SQL", "L5 算子"})          # 取自 SQL 执行历史,不是此刻、也不限所问时段
ASP_DIM = "时段内的活跃会话"
START_COL = "开始时间"

SPECS: Dict[str, TableSpec] = {
    "L1 实例内存": TableSpec(kv=True),
    "L2 内存上下文": TableSpec(keys=("memory context",), metrics=("total", "free", "used", "占比"), texts=("归类",),
                            limit=ROW_LIMIT),
    "L3 会话": TableSpec(keys=("会话",), metrics=("已用", "峰值"), texts=("用户", "应用", "状态", "SQL"), limit=ROW_LIMIT),
    "L4 SQL": TableSpec(keys=("query_id",), metrics=("耗时(ms)", "内存(执行历史)", "估算内存", "峰值内存", "下盘"),
                        texts=("warning", "SQL"), limit=ROW_LIMIT),
    "L5 算子": TableSpec(keys=("会话", "unique_sql_id"), texts=("用户@应用", "状态", "正在执行的 SQL", "SQL"),
                       limit=ROW_LIMIT),
    "L6 配置面": TableSpec(kv=True),
    ASP_DIM: TableSpec(metrics=("平均活跃会话（合计）",), texts=("主要应用（平均活跃会话）",), rank_by="平均活跃会话（合计）"),
    "时段内建立的连接": TableSpec(keys=("应用",), limit=ROW_LIMIT),
    "时段内语句的内存": TableSpec(keys=("query_id",), metrics=("耗时(ms)", "内存(执行历史)"), texts=("SQL",),
                          limit=ROW_LIMIT),
}


def _now() -> Scope:
    return Scope("此刻（实时快照，输出里没有取数时刻）")


def _scope(payload: Mapping[str, Any], dim: Mapping[str, Any]) -> Scope:
    name = str(dim.get("dimension") or "")
    if payload.get("mode") != "history":
        return _now()
    if name in NOW_DIMS:
        return _now()
    if name in HISTORY_DIMS:
        return Scope("SQL 执行历史（各行按语句开始时刻）")
    win = payload.get("window") or {}
    return window_scope(win.get("begin", ""), win.get("end", ""), "所问时段")


def _row_scope(payload: Mapping[str, Any], dim: Mapping[str, Any]) -> Optional[RowScope]:
    name = str(dim.get("dimension") or "")
    if name == ASP_DIM:
        begin = str((payload.get("window") or {}).get("begin") or "")
        return lambda row: Scope("%s 这一分钟" % row.get("分钟", ""), ts=complete_minute(str(row.get("分钟", "")), begin))
    if START_COL in (dim.get("headers") or []):
        return lambda row: at_scope(str(row.get(START_COL) or ""), "语句开始于 %s" % row.get(START_COL, ""))
    return None


def convert(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    mode = str(payload.get("mode") or "").strip()
    source = "%s %s" % (SKILL, mode) if mode else SKILL
    rules = DimsRules(source=source, specs=SPECS, scope_of=lambda dim: _scope(payload, dim),
                      row_scope_of=lambda dim: _row_scope(payload, dim))
    return dims.convert(payload, rules)
