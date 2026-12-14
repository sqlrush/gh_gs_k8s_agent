"""平台 JSON → 与 SQL 结果同一口径的扁平行(纯函数,不改入参)。

口径(与白名单 SQL 的结果对齐,巡检编排和写作不用分两套读法):
- 字段名小写蛇形;嵌套对象的键用下划线拼起来(datastore.version → datastore_version);
- 时间换成数据库时钟 'YYYY-MM-DD HH:MM:SS'(clock.py);**只换「像时刻」的值** —— db_time=360.06 这类耗时字段
  名字也以 _time 结尾,按名字一刀切会把耗时读成 1970 年;
- 数值保留数值;平台把数写成字符串的('12.5'、'93%'),由各家族函数按文档逐字段转;
- 标量列表拼成「a, b」;对象列表压成「k=v, k=v; …」一格 —— 行里不再有嵌套;
- 最后再按 api_entry.SENSITIVE_KEY 剔一遍敏感字段(与 GRMP 的过滤互为兜底,巡检镜像设计 §4.3)。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ..grmp import api_entry
from . import clock as _clock

_CAMEL = re.compile(r"(?<=[a-z0-9])([A-Z])")
_NON_WORD = re.compile(r"[^0-9a-zA-Z]+")
_TIME_NAMES = frozenset({"time", "timestamp", "date", "created", "updated", "datetime"})
_TIME_SUFFIX = ("_time", "_at", "_date", "_timestamp", "_ts")
_NUMBER = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*%?\s*$")
MAX_TEXT = 4000          # 一格文字的上限(执行计划、SQL 模板偶尔很长):超了截断并注明,免得一行吃掉上下文


def snake(key: Any) -> str:
    """'avgExecTime' / 'Avg-Exec Time' → 'avg_exec_time'。"""
    text = _CAMEL.sub(r"_\1", str(key))
    return _NON_WORD.sub("_", text).strip("_").lower()


def is_time_key(key: str) -> bool:
    k = snake(key)
    return k in _TIME_NAMES or k.endswith(_TIME_SUFFIX)


def num(value: Any) -> Optional[float]:
    """数或数字串('12'、'12.5'、'93%')→ int / float;其余(含布尔、空串)返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    m = _NUMBER.match(str(value))
    if not m:
        return None
    text = m.group(1)
    return int(text) if re.match(r"^-?\d+$", text) else float(text)


def num_or_raw(value: Any) -> Any:
    """能转成数就给数,否则给平台原值(单位、口径不明的字段用:不丢信息,也不把 '30s' 硬转成 None)。"""
    found = num(value)
    return found if found is not None else value


def text(value: Any) -> Any:
    """长文本截断(保留开头,注明原长);非字符串原样返回。"""
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return "%s…(共 %d 字,已截断)" % (value[:MAX_TEXT], len(value))
    return value


def get(doc: Any, dotted: str, default: Any = None) -> Any:
    """按 'a.b.c' 取嵌套字典里的值;任何一层不是字典或没有这个键都返回 default。"""
    cur = doc
    for part in dotted.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return default
        cur = cur[part]
    return cur


def first(doc: Any, *keys: str, default: Any = None) -> Any:
    """按顺序取第一个有值(非 None、非空串)的键;平台版本间字段改名时用(如 inspecticon_result / inspection_result)。"""
    for key in keys:
        value = get(doc, key)
        if value not in (None, ""):
            return value
    return default


def records(doc: Any, *paths: str) -> List[Mapping[str, Any]]:
    """取对象数组:doc 本身是数组就用它,否则按 paths 依次找第一个是数组的字段。元素不是对象的丢掉。"""
    found: Any = doc if isinstance(doc, list) else next(
        (get(doc, p) for p in paths if isinstance(get(doc, p), list)), [])
    return [x for x in found if isinstance(x, Mapping)]


def cell(value: Any) -> Any:
    """列表压成一格:标量列表拼逗号,对象列表压成 k=v。"""
    if not isinstance(value, list):
        return text(value)
    if all(not isinstance(x, (Mapping, list)) for x in value):
        return ", ".join(str(x) for x in value)
    parts = []
    for item in value:
        if isinstance(item, Mapping):
            parts.append(", ".join("%s=%s" % (snake(k), v) for k, v in item.items()
                                   if not isinstance(v, (dict, list)) and not api_entry.SENSITIVE_KEY.search(str(k))))
        else:
            parts.append(str(item))
    return text("; ".join(parts))


def flat(record: Mapping[str, Any], clk: _clock.Clock, prefix: str = "") -> Dict[str, Any]:
    """一条记录压平:嵌套对象拼键、列表压一格、像时刻的时间字段换库钟。返回新字典。"""
    out: Dict[str, Any] = {}
    for key, value in record.items():
        name = snake(prefix + "_" + str(key)) if prefix else snake(key)
        if isinstance(value, Mapping) and not (is_time_key(name) and _clock.looks_absolute(value)):
            out = {**out, **flat(value, clk, name)}
        elif is_time_key(name) and _clock.looks_absolute(value):
            out[name] = _clock.to_db(value, clk)
        else:
            out[name] = cell(value)
    return out


def generic_rows(data: Any, clk: _clock.Clock) -> Tuple[Dict[str, Any], ...]:
    """不认识的响应也给出能读的行:顶层是数组就逐条压平;是对象就找第一个对象数组字段逐条压平
    (同层的标量字段如 total_count 不进行);都没有就把对象本身当一行。"""
    if isinstance(data, list):
        return scrub(flat(x, clk) for x in data if isinstance(x, Mapping))
    if not isinstance(data, Mapping):
        return ()
    for value in data.values():
        if isinstance(value, list) and value and all(isinstance(x, Mapping) for x in value):
            return scrub(flat(x, clk) for x in value)
    return scrub([flat(data, clk)]) if data else ()


def scrub(rows: Iterable[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """适配后的行再按 SENSITIVE_KEY 剔一遍(任何层级),返回新元组。"""
    return tuple(api_entry.filter_response([dict(r) for r in rows]))


def window_note(total: int, kept: int, what: str) -> str:
    """「平台共 N 条,时间窗内 / 与本实例相关的 M 条」这类说明;两数相同返回空串。"""
    if total == kept:
        return ""
    return "平台返回 %d 条,%s %d 条" % (total, what, kept)
