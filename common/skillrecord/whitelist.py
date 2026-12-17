"""gaussdb-whitelist run 的 --format json → 台账条目(v1.7.1,二级取数:白名单通用取数)。

run 的输出(common/wl,IMPL-SPEC 3.1):entry{id, name, origin}、params、exec_db、raw_rows、truncated、local_sql、
columns、rows(行列表或对象列表,最多 50 行)、row_count、saved_to、fetched_at,另有 notes(截断、落盘、切库的说明)。

记法:
- 一条概况:条目编号与名称、来源(本行条目 / 我方登记 / 宽口径条目)、参数、原始行数、是否截断、本地再加工的 SQL、
  加工后行数、取数时刻。数字照抄,不换算。概况里**不写条目的 SQL 正文**(内置 SQL 不进台账、不进回答)。
- 逐行:每行的对象取标识列(名称、库名、pid、sql_id 这类)与文字列,指标取数值列,一列一条;前 DEFAULT_ROWS 行直接记,
  其后到 DETAIL_ROW_LIMIT 行是逐行明细(--dims)。客户端地址这类列不进台账(安全红线,与 base.py 同一口径)。
- 与技能实测同等(v1.7.1 w3 评测后):中间件把数值都按字符串返回,整数 / 小数形态的取值记成数字(写法不变,只是类型),
  证据门的量级核对才认得出「412 次」这类读数;摘要用短标签「条目 #编号」,对象列与数值列排在前面、每格截短,
  record 回显截在 160 字以内时账号、对象、次数这些关键列也在里面(整行原文在台账里)。
- 来源一律「gaussdb-whitelist run」(record 加前缀后是 record:gaussdb-whitelist run)。时刻:带 begin_time / end_time
  参数时按时段,否则按取数时刻。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .base import (DETAIL_ROW_LIMIT, INSTANCE, SENSITIVE_COLUMNS, RecordError, Scope, as_detail, is_blank, item,
                   looks_like_address, now_scope, truncate, window_scope)

SKILL = "gaussdb-whitelist"
SOURCE = "gaussdb-whitelist run"
OVERVIEW = "取数概况"
DEFAULT_ROWS = 5
MAX_METRICS = 6                  # 每行最多记几列数值(单次记录上限 40 条)
ORIGIN_LABELS = {"site": "本行白名单条目", "ours": "我方登记条目", "adhoc": "宽口径条目"}
_NUM = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?$")
_ID_COLUMN = re.compile(r"(?:^|_)(?:pid|sessionid|lwtid|tid|sql_?id|query_?id|unique_sql_id|oid|relid|datid|"
                        r"usesysid|xid|slot_name|datname|relname|indexrelname|schemaname|usename|rolname|name)$", re.I)
_TS_VALUE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")


def _payload(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("entry"), Mapping):
        raise RecordError("%s run 的输出不是 --format json 的形状(缺 entry)" % SKILL)
    return payload


def _entry_label(entry: Mapping[str, Any]) -> Tuple[str, str]:
    eid, name = str(entry.get("id") or "").strip(), str(entry.get("name") or "").strip()
    if not eid:
        raise RecordError("%s run 的输出缺条目编号" % SKILL)
    return eid, "白名单条目 #%s%s" % (eid, " %s" % name if name else "")


def _scope(payload: Mapping[str, Any]) -> Scope:
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    begin, end = params.get("begin_time"), params.get("end_time")
    if not is_blank(begin) and not is_blank(end):
        return window_scope(str(begin), str(end), "时段")
    return now_scope(str(payload.get("fetched_at") or "").strip())


def _rows(payload: Mapping[str, Any]) -> Tuple[List[str], List[Dict[str, Any]]]:
    cols = [str(c) for c in payload.get("columns") or []]
    out: List[Dict[str, Any]] = []
    for row in payload.get("rows") or []:
        if isinstance(row, Mapping):
            out.append({str(k): v for k, v in row.items()})
        elif isinstance(row, (list, tuple)):
            out.append(dict(zip(cols, row)))
    if not cols and out:
        cols = list(out[0])
    return cols, out


_INT = re.compile(r"^-?(?:0|[1-9]\d*)$")
_DEC = re.compile(r"^-?(?:0|[1-9]\d*)\.\d+$")
CELL_MAX = 40                    # 摘要里每一格的截断长度
ROW_MAX = 240                    # 摘要里「整行」的截断长度


def _typed(value: Any) -> Any:
    """字符串形态的整数 / 小数 → 数字(写法不变:'412' → 412,'0.5' → 0.5;'007'、'1.50' 这类改了写法的不动)。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if _INT.match(text):
        return int(text)
    if _DEC.match(text) and repr(float(text)) == text:
        return float(text)
    return value


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) or bool(_NUM.match(str(value).strip()))


def _hidden(col: str, value: Any) -> bool:
    return col.lower() in SENSITIVE_COLUMNS or looks_like_address(value)


def _split(cols: Sequence[str], row: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """(对象列, 数值列)。标识列(名称、pid、sql_id……)与非数值文字列做对象;时刻列只进摘要。"""
    keys, nums = [], []
    for col in cols:
        value = row.get(col)
        if is_blank(value) or _hidden(col, value):
            continue
        if _ID_COLUMN.search(col) or not (_is_number(value) or _TS_VALUE.match(str(value))):
            keys.append(col)
        elif _is_number(value):
            nums.append(col)
    return keys, nums


def _object(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    parts = ["%s=%s" % (k, truncate(row[k], 40)) for k in keys[:3]]
    return "，".join(parts) or INSTANCE


def _row_text(cols: Sequence[str], row: Mapping[str, Any], first: Sequence[str] = ()) -> str:
    """整行:对象列、数值列在前,其余在后;每格截短,整行再截短。"""
    order = list(dict.fromkeys([*first, *cols]))
    return truncate("，".join("%s=%s" % (c, truncate(row.get(c), CELL_MAX)) for c in order
                             if not is_blank(row.get(c)) and not _hidden(c, row.get(c))), ROW_MAX)


def _row_items(cols, row, label: str, category: str, scope: Scope) -> List[Dict[str, Any]]:
    keys, nums = _split(cols, row)
    obj = _object(row, keys)
    if not nums:
        text = _row_text(cols, row, keys)
        summary = "%s，%s：%s" % (scope.label, label, text)
        return [item(SOURCE, category, "行", text, [obj], scope, summary)]
    rest = _row_text(cols, row, nums)
    out = []
    for col in nums[:MAX_METRICS]:
        value = _typed(row[col])
        summary = "%s，%s：%s 的 %s = %s（整行：%s）" % (scope.label, label, obj, col, row[col], rest)
        out.append(item(SOURCE, category, col, value, [obj], scope, summary))
    return out


def _overview(payload: Mapping[str, Any], category: str, scope: Scope) -> Dict[str, Any]:
    entry = payload["entry"]
    origin = ORIGIN_LABELS.get(str(entry.get("origin") or ""), "白名单条目")
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    shown = "，".join("%s=%s" % (k, truncate(v, 40)) for k, v in params.items()) or "无"
    local = str(payload.get("local_sql") or "").strip()
    bits = ["来源 %s" % origin, "参数 %s" % shown, "原始 %s 行" % payload.get("raw_rows", "未给出")]
    if payload.get("truncated"):
        bits.append("已截断，只基于前面的行")
    if local:
        bits.append("本地再加工 %s" % truncate(local, 200))
    bits.append("结果 %s 行" % payload.get("row_count", "未给出"))
    if not is_blank(payload.get("exec_db")):
        bits.append("执行库 %s" % payload["exec_db"])
    notes = [truncate(n, 80) for n in payload.get("notes") or () if not is_blank(n)]
    if notes:
        bits.append("说明：%s" % "；".join(notes[:3]))
    summary = "%s，%s：%s" % (scope.label, category, "；".join(bits))
    return item(SOURCE, category, OVERVIEW, payload.get("row_count"), [INSTANCE], scope, summary)


def convert(payload: Any) -> List[Dict[str, Any]]:
    data = _payload(payload)
    eid, category = _entry_label(data["entry"])
    label = "条目 #%s" % eid
    scope = _scope(data)
    cols, rows = _rows(data)
    items = [_overview(data, category, scope)]
    for rank, row in enumerate(rows[:DETAIL_ROW_LIMIT]):
        found = _row_items(cols, row, label, category, scope)
        items += found if rank < DEFAULT_ROWS else as_detail(found)
    return items
