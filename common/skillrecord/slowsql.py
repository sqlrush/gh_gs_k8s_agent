"""gaussdb-slowsql 的 --format json → 台账条目。

stdout 是行列表(每行 sql_id / query / calls / avg_ms / total_sec / cpu_sec / rows,另加 plan_hint / plan_hint_text),
慢到最前。数取自累计视图 dbe_perf.statement:是统计重置以来的累计值,只按「最近一次执行不早于起点」筛了语句,
没有逐次执行时间;起点、终点与排除系统 SQL 的说明在 stderr,不在 JSON 里。所以口径写明是累计、ts 留空(不编),
条目一律 confirmed=False:只作背景,不当确证或潜在根因依据(与 topsql 累计榜同一处理);
要所问时段内的增量用 gaussdb-topsql --from/--to。

每行对象是 sql_id,指标是 JSON 里的数值字段(原样,不取整、不换算);语句(截短)与取计划的提示只进摘要。
榜上前 DEFAULT_ROWS 名直接记,其后到 DETAIL_ROW_LIMIT 名是逐行明细(--dims 慢 SQL)。空列表记一条「榜单为空」。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .base import DETAIL_ROW_LIMIT, INSTANCE, RecordError, Scope, as_detail, is_blank, item, truncate

SKILL = "gaussdb-slowsql"
CATEGORY = "慢 SQL"
DEFAULT_ROWS = 5            # 每名 5 个指标,单次记录上限 40 条
NO_SQL_ID = "sql_id 未给出"
ROW_METRICS: Tuple[Tuple[str, str], ...] = (
    ("calls", "调用次数"), ("avg_ms", "平均耗时(毫秒)"), ("total_sec", "总耗时(秒)"),
    ("cpu_sec", "CPU 时间(秒)"), ("rows", "返回行数"),
)
SCOPE = Scope("累计（自统计重置以来的累计值，只筛了最近一次执行不早于起点的语句；起点不在输出里，"
              "不对应所问时段 / 此刻，只作背景）")
EMPTY_NOTE = "（阈值以上没有语句，或都是被排除的系统 SQL；排除说明不在 JSON 里）"


def _rows(payload: Any) -> List[Mapping[str, Any]]:
    if not isinstance(payload, list) or not all(isinstance(r, Mapping) for r in payload):
        raise RecordError("%s 的输出不是 --format json 的形状(应是对象列表)" % SKILL)
    return payload


def _extra(row: Mapping[str, Any]) -> str:
    bits = ["计划=%s" % truncate(row["plan_hint_text"])] if not is_blank(row.get("plan_hint_text")) else []
    bits += ["query=%s" % truncate(row["query"])] if not is_blank(row.get("query")) else []
    return "（%s）" % "，".join(bits) if bits else ""


def _row_items(row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    objects = [str(row["sql_id"])] if not is_blank(row.get("sql_id")) else [NO_SQL_ID]
    extra = _extra(row)
    out = []
    for key, label in ROW_METRICS:
        value = row.get(key)
        if is_blank(value):
            continue
        summary = "%s，%s：%s 的 %s（%s）= %s%s" % (SCOPE.label, CATEGORY, objects[0], key, label, value, extra)
        out.append(item(SKILL, CATEGORY, key, value, objects, SCOPE, summary))
    return out


def _ranked(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for rank, row in enumerate(rows[:DETAIL_ROW_LIMIT]):
        items = _row_items(row)
        out += items if rank < DEFAULT_ROWS else as_detail(items)
    return out


def convert(payload: Any) -> List[Dict[str, Any]]:
    rows = _rows(payload)
    if not rows:
        summary = "%s，%s：%s 的 榜单 = 空%s" % (SCOPE.label, CATEGORY, INSTANCE, EMPTY_NOTE)
        items = [item(SKILL, CATEGORY, "榜单", "空", [INSTANCE], SCOPE, summary)]
    else:
        items = _ranked(rows)
    # 累计值只作背景,不能当确证或潜在根因依据:一律未确证
    return [dict(i, confirmed=False) for i in items]
