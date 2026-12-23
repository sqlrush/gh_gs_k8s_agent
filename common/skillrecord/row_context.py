"""在一批活动行内计算事务起点范围。仅显示语句结构，不回显参数。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

from .base import looks_like_address

_ID = r"[A-Za-z_]\w*"
_TABLE = _ID + r"(?:\." + _ID + r")?"
_DATE = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d(?::?\d\d)?)?")


@dataclass(frozen=True)
class GroupReading:
    text: str
    count: int
    recent: Optional[int]
    refs: Tuple[int, ...]


def _stamp(value):
    if _DATE.fullmatch(str(value)):
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            pass
    return None


def _name(value):
    raw = str(value or "")
    return raw if re.fullmatch(r"[\w$.-]{1,63}", raw) and not looks_like_address(raw) else ""


def statement_shape(value):
    sql = " ".join(str(value or "")[:1024].split())
    if any(marker in sql for marker in ("--", "/*", "$$", "; ")):
        return ""
    sql = re.sub(r"'(?:''|[^'])*(?:'|$)", "?", sql)
    update = re.match(r"UPDATE\s+(" + _TABLE + r")\s+SET\s+(.+)", sql, re.I | re.ASCII)
    if update:
        fields = re.split(r"\s+(?:WHERE|FROM|RETURNING)\b", update[2], flags=re.I)[0]
        keys = re.findall(r"(?:^|,)\s*(" + _ID + r")\s*=", fields, re.ASCII)
        return "UPDATE " + update[1] + (" SET " + ",".join(keys[:4]) if keys else "")
    read = re.match(r"SELECT\b.*?\sFROM\s+(" + _TABLE + r")\b", sql, re.I | re.ASCII)
    if read:
        return "SELECT " + read[1] + (" FOR UPDATE" if re.search(r"\bFOR\s+UPDATE\b", sql, re.I) else "")
    return ""


def _key(row):
    who = [_name(row.get(k)) for k in ("datname", "application_name", "usename")]
    ident = _name(row.get("unique_sql_id") or row.get("sql_id"))
    if ident == "0":
        ident = ""
    shape = statement_shape(row.get("query") or row.get("statement"))
    if not all(who) or not (shape or ident):
        return None
    return "/".join(who), ident, shape


def group_readings(columns, rows, *, sampled_at, truncated) -> Tuple[GroupReading, ...]:
    """仅对单次返回的原始行计数。缺起点、异时区或缺库时钟时不计算近十分钟数。"""
    if not {"datname", "application_name", "usename", "state"} <= set(columns):
        return ()
    now = _stamp(sampled_at)
    groups = {}
    for n, record in enumerate(rows, 1):
        row = {c: record.get(c) for c in columns}
        if str(row.get("state")).lower().strip() != "idle in transaction":
            continue
        key = _key(row)
        if key:
            groups.setdefault(key, []).append((n, _stamp(row.get("xact_start"))))
    found = []
    for (who, ident, shape), values in groups.items():
        stamps = [t for _, t in values if t]
        recent, period = None, "起点不全"
        if len(stamps) == len(values) and len({t.tzinfo for t in stamps}) == 1:
            period = f"{min(stamps)} 至 {max(stamps)}"
            if now and now.tzinfo == stamps[0].tzinfo and max(stamps) <= now:
                recent = sum((now - t).total_seconds() <= 600 for t in stamps)
                period += f"，近10分钟新开{recent}个"
        label = f"语句号 {ident}" if ident else "按结构可能合并"
        prefix = "限量样本" if truncated else "本批"
        text = f"{prefix} {who} 事务中空闲 {shape} {len(values)}个会话，{period}，{label}"
        found.append(GroupReading(text, len(values), recent, tuple(i for i, _ in values)))
    return tuple(sorted(found, key=lambda g: -g.count))


def aggregate_line(row, col, value):
    """本地 SQL 已分组时只照抄该行，不用 min/max 反推近期开启数。"""
    if col.lower() not in {"sessions", "session_count", "cnt"} or not isinstance(value, int):
        return ""
    key = _key(row)
    if not key:
        return ""
    who, ident, shape = key
    times = [_stamp(row.get(k) or row.get(k + "_xact") or row.get(k + "_xact_start")) for k in ("oldest", "newest")]
    interval = f"起点 {times[0]} 至 {times[1]}" if all(times) else "起点范围未给全"
    return f"{who} {shape} {col} = {value}，{interval}" + (f"，语句号 {ident}" if ident else "")
