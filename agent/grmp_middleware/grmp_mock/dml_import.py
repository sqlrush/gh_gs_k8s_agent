"""导入登记语句(与 docs/delivery/scripts.sql 同一形态的 INSERT)到 mock 的白名单(v1.7.1 白名单取数)。

两种用法:
  - grmp_register --import-dml <文件> --db <白名单 sqlite>:写进白名单库(mock 逐次读库,导入后清单里立刻出现;
    开着 --watch-db 时 mock 另打一行「白名单库已变化」);
  - 世界文件 whitelist.preload_ext:mock 启动时读进内存(不改库文件),来源记 ext。

认的写法:INSERT INTO grmp.script_config (列…) VALUES (…);(也认 mock 自己导出的 grmp.grmp.script_config)。
值只认字符串字面量('' 转义)、NULL、整数,以及 grmp.script_config_seq.nextval、now()、uuid() 三个调用;
多出的 uuid 列丢掉(mock 的表里没有),其余列必须正好是 script_config 的 21 列。scene 不是 AGENT 的跳过。
id 写 nextval 的按「已有最大数字 id + 1」依次编号;写了字面量 id 的照用,与已有 id 或名字撞了报错。
只用于测试替身(grmp_middleware 不交付)。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from common.grmp.script import SCRIPT_CONFIG_COLUMNS, ScriptRecord

from . import store as st

SCENE = "AGENT"
_INSERT = re.compile(r"INSERT\s+INTO\s+(?:grmp\.){1,2}script_config\s*\(([^)]*)\)\s*VALUES\s*\(", re.I)
_INTEGER = re.compile(r"-?\d+")
_CALLS = {"grmp.script_config_seq.nextval": "nextval", "now()": "now", "uuid()": "uuid"}
_DROPPED = ("uuid",)


class DmlImportError(ValueError):
    """登记语句写法不对,或与已有条目冲突。"""


def _string(text: str, i: int) -> Tuple[str, int]:
    out, j = [], i + 1
    while True:
        k = text.find("'", j)
        if k < 0:
            raise DmlImportError("字符串字面量没有闭合(偏移 %d)" % i)
        out.append(text[j:k])
        if text.startswith("''", k):
            out.append("'")
            j = k + 2
            continue
        return "".join(out), k + 1


def _values(text: str, start: int) -> List[Tuple[bool, str]]:
    """VALUES ( 之后到配对的 ):[(是否字符串, 值)]。"""
    vals: List[Tuple[bool, str]] = []
    cur, is_str, depth, i = "", False, 0, start
    while i < len(text):
        c = text[i]
        if c == "'" and not cur.strip():
            cur, i = _string(text, i)
            is_str = True
            continue
        if c in ",)" and depth == 0:
            vals.append((is_str, cur if is_str else cur.strip()))
            if c == ")":
                return vals
            cur, is_str = "", False
        elif is_str and not c.isspace():
            raise DmlImportError("字符串字面量后有多余内容(偏移 %d)" % i)
        elif not is_str:
            depth += {"(": 1, ")": -1}.get(c, 0)
            cur += c
        i += 1
    raise DmlImportError("VALUES 没有闭合")


def _value(col: str, is_str: bool, raw: str) -> Any:
    if is_str:
        return raw
    if raw.upper() == "NULL":
        return None
    if _INTEGER.fullmatch(raw):
        return int(raw)
    if raw.lower() in _CALLS:
        return ("@", _CALLS[raw.lower()])
    raise DmlImportError("%s 列的值 %r 不认识(只认字符串、NULL、整数与 %s)" % (col, raw, "、".join(_CALLS)))


def parse(text: str) -> List[Dict[str, Any]]:
    """登记语句文本 → 按出现顺序的行(列名 → 值;调用记成 ("@", 含义))。没有一条 AGENT 条目时报错。"""
    rows: List[Dict[str, Any]] = []
    for m in _INSERT.finditer(text):
        cols = [c.strip().strip('"') for c in m.group(1).split(",")]
        vals = _values(text, m.end())
        if len(cols) != len(vals):
            raise DmlImportError("列数 %d 与值数 %d 不符:%s" % (len(cols), len(vals), text[m.start():m.start() + 100]))
        row = {c: _value(c, s, v) for c, (s, v) in zip(cols, vals)}
        extra = sorted(set(row) - set(SCRIPT_CONFIG_COLUMNS) - set(_DROPPED))
        lack = sorted(set(SCRIPT_CONFIG_COLUMNS) - set(row))
        if extra or lack:
            raise DmlImportError("%s 的列与 script_config 不一致:多 %s,少 %s" % (row.get("script_name"), extra, lack))
        if row.get("scene") == SCENE:
            rows.append(row)
    if not rows:
        raise DmlImportError("没有解析出任何 scene='AGENT' 的登记语句")
    return rows


def assign(rows: Sequence[Dict[str, Any]], taken_ids: Iterable[str], taken_names: Iterable[str],
           when: Optional[str] = None) -> List[Dict[str, Any]]:
    """给每行定 id 与时间:nextval → 已有最大数字 id + 1 起依次编号;now() → when;uuid 列丢掉。返回新字典列表。"""
    ids: Set[str] = {str(x) for x in taken_ids}
    names: Set[str] = set(taken_names)
    stamp = when or _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    nxt = max([int(x) for x in ids if _INTEGER.fullmatch(x)] + [0]) + 1
    out: List[Dict[str, Any]] = []
    for row in rows:
        name = str(row.get("script_name") or "")
        if not name or name in names:
            raise DmlImportError("条目名为空或已存在:%r(要覆盖先从白名单删掉)" % name)
        rid = row["id"]
        if isinstance(rid, tuple):
            rid, nxt = str(nxt), nxt + 1
        rid = str(rid)
        if rid in ids:
            raise DmlImportError("%s 的 id %s 已被占用" % (name, rid))
        ids.add(rid)
        names.add(name)
        fixed = {c: (stamp if isinstance(v, tuple) and v[1] == "now" else v) for c, v in row.items() if c not in _DROPPED}
        out.append(dict(fixed, id=rid))
    return out


def to_record(row: Dict[str, Any]) -> ScriptRecord:
    """一行(已 assign)→ ScriptRecord(参数声明从 parameter_config 还原,dbName 路由参数不算占位参数)。"""
    params = st._params_from_config(row.get("parameter_config"))  # noqa: SLF001 —— 与白名单库读回同一口径
    fields = {c: row[c] for c in SCRIPT_CONFIG_COLUMNS if c not in ("parameter_config",)}
    return ScriptRecord(params=params, readonly=True, **fields)


def write_rows(store: "st.ScriptStore", rows: Sequence[Dict[str, Any]]) -> List[str]:
    """把已 assign 的行原样写进白名单库(parameter_config 按登记语句原文,不重新生成);只读标记一律只读。返回写入的名字。"""
    import sqlite3

    cols = list(SCRIPT_CONFIG_COLUMNS)
    sql = "INSERT INTO script_config (%s) VALUES (%s)" % (", ".join('"%s"' % c for c in cols), ", ".join("?" * len(cols)))
    con = sqlite3.connect(str(store.path))
    try:
        for row in rows:
            con.execute(sql, [row[c] for c in cols])
            con.execute("INSERT OR REPLACE INTO script_local (script_name, readonly) VALUES (?, 1)", (row["script_name"],))
        con.commit()
    except sqlite3.Error as exc:
        con.rollback()
        raise DmlImportError("写白名单库失败:%s" % exc) from exc
    finally:
        con.close()
    return [str(r["script_name"]) for r in rows]


def import_into(store: "st.ScriptStore", text: str, when: Optional[str] = None) -> List[str]:
    """解析、编号并写进白名单库;任何一条有问题都一条不写。返回导入的条目名。"""
    existing = store.list_all_including_invalid()
    rows = assign(parse(text), [r.id for r in existing], [r.script_name for r in existing], when)
    return write_rows(store, rows)
