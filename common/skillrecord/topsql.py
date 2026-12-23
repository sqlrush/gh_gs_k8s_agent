"""gaussdb-topsql 的 --format json → 台账条目。三种形状:

- 累计榜(不带 --window):stdout 是行列表(行带 io_sec / user)。口径是实例统计重置以来的累计,
  输出里没有取数时刻,ts 留空(不编);只作背景,条目一律 confirmed=False(不当确证或潜在根因依据)。
- 现场采样 / 距上次(--live-sample / --since-last):stdout 也是行列表(行带 is_new / self_sec,
  端点受限的行带 window_status)。输出里没有采样时刻与时长,ts 留空。
- 时段(--window / --from):dict(mode=span)。口径是实际评估的时段 window.begin_ts – end_ts(ts 取终点),
  所问时段与评估时段不一致、未完全覆盖时写进口径;span_note / window_warning / 排除的系统 SQL 各记一条。

每行对象是 sql_id,指标是 JSON 里的数值字段(原样,不取整、不换算);语句、用户、是否新出现只进摘要。
榜上前 DEFAULT_ROWS 名直接记,其后的名次与窗口增量未知的行算逐行明细(--dims Top SQL 才记)。
端点受限(窗口增量未知)的行:末端累计读数写明「不是窗口内增量」;可比参与方的增量按评估时段记。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .base import (DETAIL_ROW_LIMIT, INSTANCE, RecordError, Scope, as_detail, excluded_sql_item, is_blank, item,
                   truncate, window_scope)

SKILL = "gaussdb-topsql"
MODE_SPAN = "span"
MODE_DELTA = "delta"
MODE_CUMULATIVE = "cumulative"

# 行里的数值字段 → 摘要里的说法(指标名就是字段名,方便和 JSON 对照)
ROW_METRICS: Tuple[Tuple[str, str], ...] = (
    ("calls", "调用次数"), ("total_sec", "总耗时(秒)"), ("avg_ms", "平均耗时(毫秒)"),
    ("self_sec", "自身耗时(CPU+数据IO,秒)"), ("cpu_sec", "CPU 时间(秒)"), ("io_sec", "数据 IO 时间(秒)"),
    ("rows", "返回行数"), ("rows_written", "写入行数"),
)
END_METRICS: Tuple[Tuple[str, str], ...] = (
    ("end_calls", "末端累计调用"), ("end_total_sec", "末端累计耗时(秒)"), ("end_rows", "末端累计返回行"),
)
PAIRED_METRICS: Tuple[Tuple[str, str], ...] = (
    ("paired_calls", "可比参与方的窗口内调用"), ("paired_total_sec", "可比参与方的窗口内耗时(秒)"),
)
DELTA_MARKS = frozenset({"is_new", "self_sec", "window_status"})   # 行里有这些字段 = 增量榜
OBS_STATUS = {"participants_changed": "两端节点或执行用户不同", "participant_scope_unknown": "缺少节点或执行用户的计数",
              "end_only": "仅在终点榜可见", "counter_decreased": "累计计数倒退", "missing_counters": "缺少可比计数"}
NO_SQL_ID = "sql_id 未给出"
DEFAULT_ROWS = 5            # 不带 --dims 时记榜上前几名(每名 6–8 个指标,单次记录上限 40 条)

CATEGORY = {MODE_CUMULATIVE: "Top SQL（累计）", MODE_DELTA: "Top SQL（增量）", MODE_SPAN: "Top SQL（时段增量）"}
CATEGORY_OBS = "Top SQL（窗口增量未知）"
SCOPE_CUMULATIVE = Scope("累计（自统计重置以来的累计值，不对应所问时段 / 此刻，只作背景；输出里没有取数时刻）")
SCOPE_DELTA = Scope("增量（现场采样或距上次运行；输出里没有采样时刻与时长）")
END_NOTE = "末端累计读数，不是窗口内增量"


def _rows(rows: Any, what: str) -> List[Mapping[str, Any]]:
    if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
        raise RecordError("%s 的输出不是 --format json 的形状(%s 应是对象列表)" % (SKILL, what))
    return rows


def _objects(row: Mapping[str, Any]) -> List[str]:
    return [str(row["sql_id"])] if not is_blank(row.get("sql_id")) else [NO_SQL_ID]


def _extra(row: Mapping[str, Any], notes: Sequence[str] = ()) -> str:
    bits = list(notes)
    if row.get("is_new") is True:
        bits.append("新出现")
    if not is_blank(row.get("user")):
        bits.append("user=%s" % row["user"])
    if not is_blank(row.get("query")):
        bits.append("query=%s" % truncate(row["query"]))
    return "（%s）" % "，".join(bits) if bits else ""


# 窗口差值相除得到的浮点(平均耗时等)带着十几位二进制尾数(如 6.650000078194749):照抄进摘要,回答里写出来的数
# 既难读,也和「约 6.65 毫秒」对不上(v1.7.3 rc6)。只处理小数位超过 RAW_DECIMALS 的(取数 SQL 自己 ROUND 过的原样):
# ≥1 的保留 3 位小数,<1 的保留 4 位有效数字;整数与文字原样。
RAW_DECIMALS = 6
FLOAT_DECIMALS = 3
SMALL_SIG_DIGITS = 4


def shown(value: Any) -> Any:
    if not isinstance(value, float) or not math.isfinite(value):
        return value
    text = repr(value)
    if "e" in text.lower() or len(text.split(".")[-1]) <= RAW_DECIMALS:
        return value if "e" not in text.lower() or abs(value) >= 1 else float("%.*g" % (SMALL_SIG_DIGITS, value))
    if value == 0 or abs(value) >= 1:
        return round(value, FLOAT_DECIMALS)
    return float("%.*g" % (SMALL_SIG_DIGITS, value))


def _filter_function(query: Any) -> str:
    """从截短前的谓词提取单个明确限定的候选名。跳过字符串、注释及多语句。"""
    import re
    from ..wl import sqltoken

    if not isinstance(query, str) or len(query) > 16384 or "where" not in query.lower():
        return ""
    sql = sqltoken.tokenize(query)
    if sql.unterminated or len(sqltoken.statements(sql)) != 1:
        return ""
    words = sql.items
    names = set()
    active = False
    for n, w in enumerate(words):
        if w.is_word("where"):
            active = True
        if w.is_word("order", "group", "limit", "union", "returning"):
            active = False
        if not active or n + 3 >= len(words) or words[n+1].text != "." or words[n+3].text != "(":
            continue
        arg = words[n+2]
        if w.kind != sqltoken.WORD or arg.kind != sqltoken.WORD or (n and words[n-1].text == "."):
            continue
        if w.low in ("pg_catalog", "information_schema") or not all(
                re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", a) for a in (w.low, arg.low)):
            continue
        names.add(w.low + "." + arg.low)
    return next(iter(names)) if len(names) == 1 else ""


def _metric_items(row: Mapping[str, Any], metrics: Sequence[Tuple[str, str]], category: str, scope: Scope,
                  source: str, notes: Sequence[str] = ()) -> List[Dict[str, Any]]:
    objects, extra = _objects(row), _extra(row, notes)
    out = []
    for key, label in metrics:
        value = shown(row.get(key))
        if is_blank(value):
            continue
        summary = "%s，%s：%s 的 %s（%s）= %s%s" % (scope.label, category, objects[0], key, label, value, extra)
        if key == "cpu_sec" and (func := _filter_function(row.get("query"))):
            summary += "（谓词函数候选=%s）" % func
        out.append(item(source, category, key, value, objects, scope, summary))
    return out


def _obs_items(row: Mapping[str, Any], scope: Scope, end_scope: Scope, source: str) -> List[Dict[str, Any]]:
    status = str(row.get("window_status") or "")
    why = "%s %s" % (status, OBS_STATUS[status]) if status in OBS_STATUS else status
    out = _metric_items(row, END_METRICS, CATEGORY_OBS, end_scope, source, ("端点情况=%s" % why, END_NOTE))
    paired = row.get("paired_participants")
    return out + _metric_items(row, PAIRED_METRICS, CATEGORY_OBS, scope, source,
                               ("端点情况=%s" % why, "可比参与方 %s 组" % paired))


def _list_items(rows: List[Mapping[str, Any]], mode: str, scope: Scope, end_scope: Scope,
                source: str) -> List[Dict[str, Any]]:
    """榜上前 DEFAULT_ROWS 名直接记;其后的名次与窗口增量未知的行是逐行明细(--dims Top SQL 才记),各最多 DETAIL_ROW_LIMIT 行。"""
    out: List[Dict[str, Any]] = []
    ranked = [r for r in rows if "window_status" not in r][:DETAIL_ROW_LIMIT]
    for rank, row in enumerate(ranked):
        items = _metric_items(row, ROW_METRICS, CATEGORY[mode], scope, source)
        out += items if rank < DEFAULT_ROWS else as_detail(items)
    for row in [r for r in rows if "window_status" in r][:DETAIL_ROW_LIMIT]:
        out += as_detail(_obs_items(row, scope, end_scope, source))
    return out


def _note(category: str, metric: str, value: Any, objects: Sequence[str], scope: Scope, source: str,
          extra: str = "") -> Dict[str, Any]:
    summary = "%s，%s：%s 的 %s = %s%s" % (scope.label, category, "、".join(objects), metric, value, extra)
    return item(source, category, metric, value, objects, scope, summary)


def _convert_list(rows: List[Any]) -> List[Dict[str, Any]]:
    rows = _rows(rows, "行列表")
    if not rows:
        empty = _note("Top SQL", "榜单", "空", [INSTANCE], Scope("输出为空列表（累计 / 增量口径无从分辨）"), SKILL)
        return [dict(empty, confirmed=False)]           # 可能是累计榜:同累计榜只作背景
    mode = MODE_DELTA if any(DELTA_MARKS & set(r) for r in rows) else MODE_CUMULATIVE
    scope = SCOPE_DELTA if mode == MODE_DELTA else SCOPE_CUMULATIVE
    end_scope = Scope("增量的终点（输出里没有采样时刻）")
    items = _list_items(rows, mode, scope, end_scope, "%s %s" % (SKILL, mode))
    # 累计榜只作背景,不能当确证或潜在根因依据(与首诊对累计榜的处理一致):一律未确证
    return [dict(i, confirmed=False) for i in items] if mode == MODE_CUMULATIVE else items


def _span_scope(payload: Mapping[str, Any]) -> Scope:
    win = payload.get("window") or {}
    base = window_scope(win.get("begin_ts", ""), win.get("end_ts", ""), "评估时段")
    want = (str(payload.get("want_from") or ""), str(payload.get("want_to") or ""))
    notes = []
    if all(want) and want != (base.begin, base.end):
        notes.append("所问 %s – %s" % want)
    if payload.get("complete") is False:
        notes.append("未完全覆盖所问时段")
    label = "%s（%s）" % (base.label, "；".join(notes)) if notes else base.label
    return Scope(label, ts=base.ts, begin=base.begin, end=base.end)


def _span_notes(payload: Mapping[str, Any], scope: Scope, source: str) -> List[Dict[str, Any]]:
    cat = CATEGORY[MODE_SPAN]
    out = []
    for key, metric in (("span_note", "口径"), ("window_warning", "窗口提示")):
        if not is_blank(payload.get(key)):
            out.append(_note(cat, metric, str(payload[key]).strip(), [INSTANCE], scope, source))
    if payload.get("reset") is True:
        out.append(_note(cat, "reset", True, [INSTANCE], scope, source, "（窗口内累计计数发生过重置）"))
    excluded = excluded_sql_item(payload.get("system_sql"), cat, scope, source)
    return out + ([excluded] if excluded else [])


def _convert_span(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if payload.get("mode") != MODE_SPAN or not isinstance(payload.get("rows"), list):
        raise RecordError("%s 的输出不是 --format json 的形状(dict 只有时段模式 mode=span、带 rows)" % SKILL)
    scope = _span_scope(payload)
    end = str((payload.get("window") or {}).get("end_ts") or "")
    end_scope = Scope("评估时段终点 %s" % end, ts=end)
    by = str(payload.get("by") or "").strip()
    source = "%s %s --by %s" % (SKILL, MODE_SPAN, by) if by else "%s %s" % (SKILL, MODE_SPAN)
    rows = _rows(payload["rows"], "rows") + _rows(payload.get("endpoint_observations") or [], "endpoint_observations")
    return _span_notes(payload, scope, source) + _list_items(rows, MODE_SPAN, scope, end_scope, source)


def convert(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, Mapping):
        return _convert_span(payload)
    return _convert_list(payload)
