"""从同一次返回的约束与索引定义核对列序。仅作为候选线索，不能证明索引可用。"""
from __future__ import annotations

import re
from typing import Any, List, Mapping, Sequence, Tuple

METRIC = "外键列序对照"
_NAME = r"[a-z_][a-z0-9_]{0,62}"
_COLS = rf"{_NAME}(?:\s*,\s*{_NAME}){{0,15}}"
_FLAGS = re.ASCII | re.I
_FK = re.compile(rf"FOREIGN KEY\s*\(({_COLS})\)\s+REFERENCES\s+({_NAME}\.{_NAME})\s*\({_COLS}\)", _FLAGS)
_INDEX = re.compile(rf"CREATE (?:UNIQUE )?INDEX ({_NAME}) ON ({_NAME})\.({_NAME})"
                    rf"(?: USING btree)?\s*\(({_COLS})\)(?: TABLESPACE {_NAME})?", _FLAGS)
_KEYS = {"obj_type", "object_name", "table_name", "definition"}


def _names(raw: str) -> Tuple[str, ...]:
    return tuple(s.strip() for s in raw.split(","))


def _compare(table: str, schema: str, keys: Tuple[str, ...], rows: Sequence[Mapping[str, Any]]) -> str:
    schemas = set()
    choices = []
    unknown = False
    for row in rows:
        if row.get("obj_type") != "index" or row.get("table_name") != table:
            continue
        match = _INDEX.fullmatch(str(row.get("definition", "")))
        if not match or (match[1], match[3]) != (row.get("object_name"), table):
            unknown = True
            continue
        if schema and schema != match[2]:
            continue
        schemas.add(match[2])
        cols = _names(match[4])
        if cols[:len(keys)] == keys:
            choices.append((0, f"{match[1]} 前导匹配"))
        elif set(keys).intersection(cols):
            pos = f"，{keys[0]} 在第 {cols.index(keys[0]) + 1} 列" if len(keys) == 1 else ""
            choices.append((1, f"{match[1]} 非前导或列序不全，首列 {cols[0]}{pos}"))
    if len(schemas) > 1:
        return "同名子表模式歧义，未能核对列序"
    if not choices:
        return "定义不完整或超出解析范围，未能核对列序" if unknown else "本批未见匹配，不能断定无索引"
    rank, text = min(choices)
    if rank:
        text += "，本批未确认前导覆盖"
    return text + "，可用性未核实" + ("，另有定义未能核对" if unknown else "")


def comparisons(payload: Mapping[str, Any], cols: Sequence[str],
                rows: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str, str]]:
    """只解析完整、普通标识符构成的简单定义；不执行定义，不跨快照拼接。"""
    if (not _KEYS.issubset(cols) or len(set(cols)) != len(cols) or not rows or len(rows) > 50
            or not any(row.get("obj_type") == "index" for row in rows)
            or payload.get("truncated") or payload.get("local_sql")
            or any(payload.get(k, len(rows)) != len(rows) for k in ("row_count", "raw_rows"))):
        return []
    result = []
    for row in rows:
        if row.get("obj_type") != "fk":
            continue
        name, table = str(row.get("object_name") or ""), str(row.get("table_name") or "")
        schema = str(row.get("child_schema") or "")
        if not all(re.fullmatch(_NAME, s) for s in (name, table, schema or "_")):
            continue
        fk = _FK.fullmatch(str(row.get("definition", "")))
        if not fk:
            continue
        keys = _names(fk[1])
        target = f"{schema}.{table}" if schema else table
        known = schema or _child_schema(table, fk[2], rows)
        scope = "" if known else "（按同名表比较，子表模式待核实）"
        state = _compare(table, schema, keys, rows)
        shown = f"{known}.{table}" if known else table
        result.append((name, target, f"{shown}.{name} ({', '.join(keys)}) 引用 {fk[2]}，{state}{scope}"))
    return result


def _child_schema(table: str, parent: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """行里没给子表模式时,同一批索引定义里这张表只出现在一个模式、且与父表同一模式的,按它写(v1.7.8:原先一律写
    「子表模式待核实」,索引定义已给出模式的也照写)。认不出为空串。"""
    found = {m[2] for row in rows if row.get("obj_type") == "index" and row.get("table_name") == table
             for m in [_INDEX.fullmatch(str(row.get("definition", "")))] if m and m[3] == table}
    only = next(iter(found)) if len(found) == 1 else ""
    return only if only and parent.split(".")[0] == only else ""
