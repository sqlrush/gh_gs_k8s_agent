"""gaussdb-procinfo 的 --format json → 台账条目。

输出是一个 dict:proc(定义元信息)、structure(源码静态扫描出的结构问题)、embedded(源码里的内嵌语句)、
runtime(此刻在执行这个过程的会话、过程里各条语句在语句统计里的累计)、gucs(关键参数)。
找不到过程时输出是 {not_found: …}:不是实测,抛 RecordError 并带上技能的判定说明。

- 对象:过程写成「模式[.包].过程名」;正在执行的会话写成「会话 <sessionid>」(连同过程名);语句统计的对象是 sql_id。
  账号、客户端地址不当对象(客户端地址一律不进台账),应用名、等待事件、阻塞者只进摘要。
- 口径:正在执行的会话与关键参数是此刻(输出里没有检查时刻,ts 留空);语句统计是自统计重置以来的累计,
  不对应此刻或所问时段,条目 confirmed=False 只作背景(与 topsql 累计榜同一处理);结构扫描是对源码的静态检查。
- 会话没取到 / 语句统计没取到各记一条「不可用」及原因,不当成没有;取到了但为空记一条说明。
- 结构问题、语句统计各取前 DEFAULT_ROWS 行直接记,其后到 DETAIL_ROW_LIMIT 行是逐行明细;内嵌语句与关键参数
  全部是逐行明细(--dims 内嵌语句 / --dims 关键参数)。数字原样照抄。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .base import (DETAIL_ROW_LIMIT, RecordError, Scope, as_detail, is_blank, item, looks_like_address, now_scope,
                   truncate)

SKILL = "gaussdb-procinfo"
DEFAULT_ROWS = 5
UNAVAILABLE = "不可用"

CAT_STRUCT = "过程结构问题（静态扫描）"
CAT_EMBEDDED = "内嵌语句"
CAT_CALLS = "正在执行该过程的会话"
CAT_CALL_STATS = "过程调用统计（累计）"
CAT_STMTS = "过程内语句统计（累计）"
CAT_CALLEES = "过程调用的其他过程 / 函数"
CAT_GUCS = "关键参数"

CALL_METRICS: Tuple[Tuple[str, str], ...] = (("call_sec", "本次调用已执行秒数"), ("xact_sec", "当前事务已执行秒数"))
CALL_TEXTS: Tuple[Tuple[str, str], ...] = (("pid", "pid"), ("state", "状态"), ("wait", "等待"),
                                           ("blocked_by", "被会话阻塞"), ("app", "应用"), ("args", "入参"))
STMT_METRICS: Tuple[Tuple[str, str], ...] = (
    ("calls", "调用次数"), ("total_sec", "总耗时(秒)"), ("avg_ms", "平均耗时(毫秒)"),
    ("cpu_sec", "CPU 时间(秒)"), ("io_sec", "数据 IO 时间(秒)"),
)
STATIC_SCOPE = Scope("源码静态检查（不是运行时读数）")
CUMULATIVE_SCOPE = Scope("累计（自统计重置以来的累计值，不对应此刻 / 所问时段，只作背景；输出里没有取数时刻）")


def _note(category: str, metric: str, value: Any, objects: Sequence[str], scope: Scope,
          extra: str = "") -> Dict[str, Any]:
    summary = "%s，%s：%s 的 %s = %s%s" % (scope.label, category, "、".join(objects), metric, value, extra)
    return item(SKILL, category, metric, value, objects, scope, summary)


def _extra(row: Mapping[str, Any], cols: Sequence[Tuple[str, str]]) -> str:
    bits = ["%s=%s" % (label, truncate(row.get(col))) for col, label in cols
            if not is_blank(row.get(col)) and not looks_like_address(row.get(col))]
    return "（%s）" % "，".join(bits) if bits else ""


def _list(data: Mapping[str, Any], key: str) -> List[Mapping[str, Any]]:
    rows = data.get(key) or []
    return [r for r in rows if isinstance(r, Mapping)] if isinstance(rows, list) else []


def _ranked(per_row: Sequence[List[Dict[str, Any]]], head: int = DEFAULT_ROWS) -> List[Dict[str, Any]]:
    """前 head 行直接记,其后到 DETAIL_ROW_LIMIT 行是逐行明细。"""
    out: List[Dict[str, Any]] = []
    for rank, items in enumerate([x for x in per_row if x][:DETAIL_ROW_LIMIT]):
        out += items if rank < head else as_detail(items)
    return out


def proc_name(proc: Mapping[str, Any]) -> str:
    return ".".join(str(proc.get(k)).strip() for k in ("schema", "package", "name") if not is_blank(proc.get(k)))


def _struct_items(payload: Mapping[str, Any], name: str) -> List[Dict[str, Any]]:
    rows = [[_note(CAT_STRUCT, "结构问题（%s）" % r.get("kind"), "第 %s 行" % r.get("line"), [name], STATIC_SCOPE,
                   _extra(r, (("snippet", "片段"),)))] for r in _list(payload, "structure") if not is_blank(r.get("kind"))]
    return _ranked(rows)


def _embedded_items(payload: Mapping[str, Any], name: str) -> List[Dict[str, Any]]:
    rows = [[_note(CAT_EMBEDDED, "内嵌语句（%s）" % r.get("kind"), "第 %s 行" % r.get("line"), [name], STATIC_SCOPE,
                   _extra(r, (("sql", "SQL"),)))] for r in _list(payload, "embedded")]
    return _ranked(rows, head=0)


def _call_row(row: Mapping[str, Any], name: str, scope: Scope) -> List[Dict[str, Any]]:
    objects = (["会话 %s" % row["sessionid"]] if not is_blank(row.get("sessionid")) else []) + [name]
    extra = _extra(row, CALL_TEXTS)
    return [_note(CAT_CALLS, key, row.get(key), objects, scope, extra)
            for key, _ in CALL_METRICS if not is_blank(row.get(key))]


def _call_items(runtime: Mapping[str, Any], name: str, scope: Scope) -> List[Dict[str, Any]]:
    calls = runtime.get("running_calls")
    if calls is None:
        why = str(runtime.get("running_calls_unavailable") or "原因未知").strip()
        return [_note(CAT_CALLS, UNAVAILABLE, why, [name], scope)]
    rows = _list(runtime, "running_calls")
    if not rows:
        return [_note(CAT_CALLS, "正在执行的会话", "没有", [name], scope)]
    return _ranked([_call_row(r, name, scope) for r in rows])


def _stat_row(row: Mapping[str, Any], category: str, objects: Sequence[str]) -> List[Dict[str, Any]]:
    extra = _extra(row, (("line", "源码行"), ("query", "query")))
    return [_note(category, key, row.get(key), objects, CUMULATIVE_SCOPE, extra)
            for key, _ in STMT_METRICS if not is_blank(row.get(key))]


def _stmt_items(runtime: Mapping[str, Any], name: str) -> List[Dict[str, Any]]:
    out = [i for r in _list(runtime, "call_stats") for i in _stat_row(r, CAT_CALL_STATS, [name])]
    if runtime.get("statements") is None:
        why = str(runtime.get("statements_unavailable") or "原因未知").strip()
        return out + [_note(CAT_STMTS, UNAVAILABLE, why, [name], CUMULATIVE_SCOPE)]
    rows = _list(runtime, "statements")
    if not rows:
        scanned = runtime.get("statements_scanned")
        return out + [_note(CAT_STMTS, "按总耗时扫描的语句统计条数（过程里的语句一条也没对上）", scanned, [name],
                            CUMULATIVE_SCOPE)]
    per_row = [_stat_row(r, CAT_STMTS, [str(r.get("sql_id") or "sql_id 未给出")]) for r in rows]
    return out + _ranked(per_row)


def _runtime_items(payload: Mapping[str, Any], name: str, scope: Scope) -> List[Dict[str, Any]]:
    runtime = payload.get("runtime")
    if not isinstance(runtime, Mapping):
        why = str(payload.get("runtime_note") or "运行时线索没有采集").strip()
        return [_note(CAT_CALLS, UNAVAILABLE, truncate(why, 120), [name], scope)]
    cumulative = [dict(i, confirmed=False) for i in _stmt_items(runtime, name)]   # 累计值只作背景
    callees = [str(c) for c in runtime.get("callees") or [] if not is_blank(c)]
    called = [_note(CAT_CALLEES, "被调用者", "、".join(callees), [name], STATIC_SCOPE)] if callees else []
    return _call_items(runtime, name, scope) + cumulative + called


def _guc_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    rows = [[_note(CAT_GUCS, "setting", r.get("setting"), [str(r["name"])], scope, _extra(r, (("unit", "单位"),)))]
            for r in _list(payload, "gucs") if not is_blank(r.get("name")) and not is_blank(r.get("setting"))]
    return _ranked(rows, head=0)


def _not_found(payload: Mapping[str, Any]) -> RecordError:
    nf = payload.get("not_found") if isinstance(payload.get("not_found"), Mapping) else {}
    return RecordError("%s 没找到过程 %s(%s):%s,没有可记的实测" % (
        SKILL, nf.get("proc") or "", nf.get("verdict") or "", truncate(nf.get("summary"), 120)))


def convert(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, Mapping) and "not_found" in payload:
        raise _not_found(payload)
    if not isinstance(payload, Mapping) or not isinstance(payload.get("proc"), Mapping):
        raise RecordError("%s 的输出不是 --format json 的形状(应是带 proc 的对象)" % SKILL)
    name = proc_name(payload["proc"]) or "过程名未给出"
    scope = now_scope("")
    return (_struct_items(payload, name) + _runtime_items(payload, name, scope)
            + _embedded_items(payload, name) + _guc_items(payload, scope))
