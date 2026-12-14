"""变更追溯里「统计信息与回收更新」的明细:统计记下的行数 / 页数与实际对比,区分手工与自动收集。

原来每张表只有活 / 死元组和一个最近时间:看不出「统计被记成 0 行」这类会直接把计划带偏的情况,
也分不清是 ANALYZE 命令(手工或作业执行)收的,还是自动清理(autovacuum)收的。
这里按表名再取一次表的统计行数(reltuples)、统计时页数(relpages)与当前页数,逐表对比:
  - 统计行数为 0、实时活元组不为 0:计划按空表估算;
  - 统计行数比实时活元组少一个数量级以上:估算严重偏小;
  - 统计之后表又长了一倍以上(当前页数 ≥ 统计时页数 × 2):统计收集时数据还没写完。
只读;表名来自变更清单本身(数据库返回的名字),只收合法标识符,拼成脚本要求的带引号列表。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .grmp.safe_call import safe_run

TABLES_SCRIPT = "sqltune.tables"
MAX_TABLES = 50
UNDER_ESTIMATE_RATIO = 10       # 实时活元组 / 统计行数 超过这个倍数算严重偏小
MIN_ROWS_FOR_RATIO = 10_000     # 小表不比倍数
GROWTH_RATIO = 2                # 当前页数 / 统计时页数 超过这个倍数算统计之后又长了
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_KINDS = (("last_analyze", "手工 ANALYZE"), ("last_autoanalyze", "自动 ANALYZE"),
          ("last_vacuum", "手工 VACUUM"), ("last_autovacuum", "自动 VACUUM"))
LEGEND = "「手工」= 执行了 ANALYZE / VACUUM 命令(含定时作业执行的),「自动」= 自动清理(autovacuum)收的。"


def _num(v: Any) -> Optional[float]:
    try:
        return float(str(v))
    except (TypeError, ValueError):
        return None


def _names_literal(rows: Sequence[Mapping[str, Any]]) -> str:
    names: List[str] = []
    for r in rows:
        n = str(r.get("table_name") or "")
        if _IDENT.match(n) and n not in names:
            names.append(n)
    return ",".join("'%s'" % n for n in names[:MAX_TABLES])


def enrich(runner: Any, rows: Sequence[Mapping[str, Any]]) -> Tuple[Tuple[Dict[str, Any], ...], str]:
    """(补上 reltuples / relpages / curpages 的新行, 取不到的原因)。取不到时原行照旧返回,原因非空。"""
    base = tuple(dict(r) for r in rows)
    literal = _names_literal(rows)
    if not literal:
        return base, ""
    res = safe_run(runner, TABLES_SCRIPT, {"names": literal})
    if not res.ok:
        return base, res.reason or "原因未知"
    by_key = {(str(t.get("nspname") or ""), str(t.get("relname") or "")): t for t in res.rows}
    out = []
    for r in base:
        t = by_key.get((str(r.get("schema_name") or ""), str(r.get("table_name") or "")))
        out.append({**r, **({"reltuples": t.get("reltuples"), "relpages": t.get("relpages"),
                             "curpages": t.get("curpages")} if t else {})})
    return tuple(out), ""


def flags(row: Mapping[str, Any]) -> List[str]:
    """统计与实际对不上的地方(没有补上统计行数时为空)。"""
    rel, live = _num(row.get("reltuples")), _num(row.get("n_live_tup"))
    pages, cur = _num(row.get("relpages")), _num(row.get("curpages"))
    out: List[str] = []
    if rel is not None and live is not None:
        if rel <= 0 < live:
            out.append("统计记为 0 行、实时活元组 %d 行:计划会按空表估算" % live)
        elif rel > 0 and live >= MIN_ROWS_FOR_RATIO and live > rel * UNDER_ESTIMATE_RATIO:
            out.append("统计行数 %d 比实时活元组 %d 少一个数量级以上:估算严重偏小" % (rel, live))
    if pages is not None and cur is not None and pages > 0 and cur >= pages * GROWTH_RATIO:
        out.append("统计之后表又长了(统计时 %d 页、现在 %d 页):收集时数据还没写完" % (pages, cur))
    return out


def _when(row: Mapping[str, Any]) -> str:
    parts = ["%s @ %s" % (label, row.get(k)) for k, label in _KINDS if row.get(k)]
    return ";".join(parts) or "时间未知"


def _latest(row: Mapping[str, Any]) -> str:
    """最近一次收集的时间和方式(同一秒的几种一起写)。"""
    stamps = {k: str(row.get(k)) for k, _ in _KINDS if row.get(k)}
    if not stamps:
        return "时间未知"
    ts = max(stamps.values())
    return "%s(%s)" % (ts, "、".join(label for k, label in _KINDS if stamps.get(k) == ts))


def _count(v: Any) -> str:
    """行数 / 页数:整数值去掉「.0」(目录里的页数、行数常以浮点返回)。"""
    if v in (None, ""):
        return "未知"
    n = _num(v)
    return str(int(n)) if n is not None and n == int(n) else str(v)


def stats_line(row: Mapping[str, Any], detail: bool = False) -> str:
    """一张表一行。概要写活 / 死元组、最近一次收集的时间与方式和对不上的地方;
    明细再加统计行数 / 页数,四种收集(手工 / 自动 × ANALYZE / VACUUM)各自的时间。"""
    obj = ".".join(p for p in (row.get("schema_name"), row.get("table_name")) if p)
    head = "- `%s` live=%s dead=%s" % (obj, _count(row.get("n_live_tup")), _count(row.get("n_dead_tup")))
    if not detail:
        head += " @ " + _latest(row)
    else:
        if row.get("reltuples") not in (None, ""):
            head += " ｜ 统计行数 reltuples=%s(统计时 %s 页、现在 %s 页)" % (
                _count(row.get("reltuples")), _count(row.get("relpages")), _count(row.get("curpages")))
        head += " ｜ " + _when(row)
    marks = flags(row)
    return head + ("" if not marks else " ｜ 注意:" + ";".join(marks))
