"""登录摘要里的「业务库大表」一行:env.top_tables 按总大小(含索引与大字段)排的前几张表(纯函数,无 IO)。

建档时就在业务库采了这条(按 pg_total_relation_size 排序),原先只用来推算自动清理的预期,任何输出都看不到:
问「最大的几张表」「哪些表最占空间」时没有出处,而能看到的其他表清单(按本体页数、按死元组)会漏掉本体很小、
大字段或索引占大头的表。每张表写总大小,有本体大小时再拆成「本体」与「索引和大字段」两部分。
连的是 postgres 库时取到的是 postgres 库自己的表,不是业务表,不出这一行。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

HEAD = "业务库大表"
TOP_TABLES = 10
POSTGRES = "postgres"


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def human_bytes(value: Optional[int]) -> str:
    """与 gaussdb-health 存储维度同一写法(1 位小数,G / M / K / B)。"""
    if value is None:
        return "未知"
    size = max(0, int(value))
    for unit, shift in (("G", 30), ("M", 20), ("K", 10)):
        if size >= 1 << shift:
            return "%.1f%s" % (size / float(1 << shift), unit)
    return "%dB" % size


def table_text(row: Mapping[str, Any]) -> str:
    name = ".".join(part for part in (str(row.get("schema") or ""), str(row.get("table") or "")) if part)
    total, heap = _int(row.get("total_bytes")), _int(row.get("table_bytes"))
    if heap is None or total is None or heap > total:
        return "%s %s" % (name, human_bytes(total))
    return "%s %s（本体 %s，索引与大字段 %s）" % (name, human_bytes(total), human_bytes(heap), human_bytes(total - heap))


def fetched_database(conn: Any) -> str:
    """env.top_tables 实际在哪个库上取的数:中间件模式只有核实过能切库(route_db)才是业务库,否则在 postgres 上执行;
    直连模式就是连接的库。"""
    if str(getattr(conn, "driver", "") or "") == "grmp":
        return str(getattr(conn, "route_db", "") or "")
    return str(getattr(conn, "database", "") or "")


def summary_line(rows: Sequence[Mapping[str, Any]], *, database: str, label: str = "",
                 top: int = TOP_TABLES) -> str:
    """「业务库大表」一行;连的是 postgres 库或没有表时返回空串。"""
    if not database or database.lower() == POSTGRES:
        return ""
    tables = sorted((r for r in rows if isinstance(r, Mapping)), key=lambda r: -(_int(r.get("total_bytes")) or 0))
    if not tables:
        return ""
    more = "；另有 %d 张未列出" % (len(tables) - top) if len(tables) > top else ""
    tag = "%s；" % label if label else ""
    return "- **%s**（%s%s 库，按总大小排，含索引与大字段）：%s%s" % (
        HEAD, tag, database, "；".join(table_text(t) for t in tables[:top]), more)


__all__ = ["HEAD", "TOP_TABLES", "human_bytes", "fetched_database", "table_text", "summary_line"]
