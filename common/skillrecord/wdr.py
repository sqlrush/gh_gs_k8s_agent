"""gaussdb-wdr collect 的 --format json(证据包)→ 台账条目。

各维度都是两次 WDR 快照之间的增量:时间口径写明快照号、起止时刻与时长(ts 取终点,只到分钟的补成秒),
节点名像地址时不写。每个维度按 dims.py 转:概况一条、表格逐格、表后附注一条、发现逐条;
Top SQL 的对象是 sql_id(语句只进摘要),技能写明排除的系统 SQL 另记一条。
快照窗口读不到(window_error)记一条「不可用」,不当成没问题。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from . import dims
from .base import (INSTANCE, RecordError, Scope, TableSpec, excluded_sql_item, is_blank, item, looks_like_address,
                   window_scope)
from .dims import DimsRules

SKILL = "gaussdb-wdr"
SOURCE = "gaussdb-wdr collect"
ROW_LIMIT = dims.FALLBACK_ROW_LIMIT
TOP_SQL = "Top SQL"
WINDOW_CATEGORY = "快照窗口"
SCOPE_NAMES = {"node": "单节点", "cluster": "全集群"}

# 指标列不写死(wdr 加列时照样转),只标对象列和只进摘要的文字列
SPECS = {
    "Load Profile": TableSpec(),
    "Database Stat": TableSpec(),
    TOP_SQL: TableSpec(keys=("sql_id",), texts=("query",), limit=ROW_LIMIT),
    "Wait Events / Classes": TableSpec(keys=("等待类",), texts=("主要事件",)),
    "Checkpoint / BgWriter / Redo": TableSpec(),
    "Write Sources": TableSpec(keys=("表",), limit=ROW_LIMIT),
    "Cache / Memory": TableSpec(keys=("对象",), limit=ROW_LIMIT),
    "File IO": TableSpec(keys=("文件",), limit=ROW_LIMIT),
}


def _scope(window: Mapping[str, Any]) -> Scope:
    base = window_scope(window.get("begin_ts", ""), window.get("end_ts", ""), "")
    span = base.label.strip() if base.label.strip() != "–" else "起止时刻未给出"
    bits = ["%s 分钟" % window["duration_min"]] if window.get("duration_min") else []
    where = SCOPE_NAMES.get(str(window.get("scope") or ""), str(window.get("scope") or ""))
    node = str(window.get("node") or "").strip()
    bits += [where] if where else []
    bits += ["节点 %s" % node] if node and not looks_like_address(node) else []
    label = "WDR 快照 %s → %s（%s）" % (window.get("begin_id", ""), window.get("end_id", ""), "，".join([span] + bits))
    return Scope(label, ts=base.ts, begin=base.begin, end=base.end)


def _window_error(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    err = str(payload.get("window_error") or "").strip()
    if not err:
        return []
    summary = "%s，%s 不可用：%s" % (scope.label, WINDOW_CATEGORY, err)
    return [item(SOURCE, WINDOW_CATEGORY, "不可用", err, [INSTANCE], scope, summary)]


def _excluded(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    out = []
    for dim in payload.get("dims") or []:
        if isinstance(dim, Mapping) and dim.get("dimension") == TOP_SQL and not is_blank(dim.get("notes")):
            one = excluded_sql_item(dim.get("notes"), TOP_SQL, scope, SOURCE)
            out += [one] if one else []
    return out


def convert(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(payload.get("window"), Mapping) or not isinstance(payload.get("dims"), list):
        raise RecordError("%s 的输出不是 collect --format json 的形状(要有 window 与 dims)" % SKILL)
    scope = _scope(payload["window"])
    rules = DimsRules(source=SOURCE, specs=SPECS, scope_of=lambda dim: scope)
    return _window_error(payload, scope) + dims.convert(payload, rules) + _excluded(payload, scope)
