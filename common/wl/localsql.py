"""本机再加工:把白名单条目取回的行装进内存 SQLite 表 t,执行模型给的本地 SQL(筛选、排序、分组汇总)。

- 列名照原样;类型推断:整列(空串不算)都能转成整数 / 小数就按数,都像时间就按时间(规范成 YYYY-MM-DD HH:MM:SS 文本,
  SQLite 的时间函数与比较都认),其余按文本。数值列与时间列里的空串当 NULL。
- 安全:授权回调只允许读表 t 和内置函数;ATTACH、PRAGMA、写表、建表、扩展加载一律拒绝。只在本进程内存里,不碰数据库。
- 只认 SQLite 语法;GaussDB 特有的写法报错时给改写提示。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

TABLE = "t"
MAX_STEPS = 20_000_000          # 进度回调计数上限:防一条递归 CTE 把进程卡死
_INT = re.compile(r"^-?\d+$")
_FLOAT = re.compile(r"^-?(\d+\.\d*|\.\d+|\d+)([eE][-+]?\d+)?$")
_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(:\d{2}(\.\d+)?)?)([+-]\d{2}(:?\d{2})?)?$")
_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", None)
_DENY_FUNCS = frozenset({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"})
_HINTS = (
    (re.compile(r"no such function: (\w+)", re.I),
     "本地 SQL 只支持 SQLite 语法，函数 %s 在这里不可用（常见改写：now() → datetime('now')（'now' 按库当前时刻算，"
     "不要再加 'localtime'；算时长优先用条目给出的时长列）；"
     "date_trunc / to_char → strftime；string_agg → group_concat；extract(epoch from x) → strftime('%%s', x)）"),
    (re.compile(r"unrecognized token: \":\"|near \":\"", re.I), "本地 SQL 不支持 :: 类型转换，请改成 CAST(x AS INTEGER / REAL / TEXT)"),
    (re.compile(r"no such table: (\w+)", re.I), "本地 SQL 的表名固定为 t（没有表 %s）"),
    (re.compile(r"no such column: ([\w.]+)", re.I), "t 里没有列 %s；可用的列见 run 输出的 columns"),
    (re.compile(r"not authorized|prohibited", re.I), "本地 SQL 只能读表 t（不允许 ATTACH、PRAGMA、写表、建表、加载扩展、读系统表）"),
    (re.compile(r"one statement at a time", re.I), "本地 SQL 一次只能写一条语句"),
)


class LocalSqlError(ValueError):
    """本地 SQL 执行不了:语法、权限或超出计算上限。"""


@dataclasses.dataclass(frozen=True)
class LocalResult:
    columns: Tuple[str, ...]
    rows: Tuple[Tuple[Any, ...], ...]


def _norm_time(text: str) -> Optional[str]:
    m = _TIME.match(text.strip())
    if not m:
        return None
    clock = m.group(2) if m.group(3) else m.group(2) + ":00"
    return "%s %s" % (m.group(1), clock)


def infer_type(values: Sequence[str]) -> str:
    """INTEGER / REAL / TIME / TEXT(空串不参与判断;全空按 TEXT)。"""
    seen = [v.strip() for v in values if v is not None and str(v).strip() != ""]
    if not seen:
        return "TEXT"
    if all(_INT.match(v) for v in seen):
        return "INTEGER"
    if all(_FLOAT.match(v) for v in seen):
        return "REAL"
    if all(_norm_time(v) for v in seen):
        return "TIME"
    return "TEXT"


def _cast(value: Any, kind: str) -> Any:
    if value is None:
        return None
    text = str(value)
    if kind == "TEXT":
        return text
    if not text.strip():
        return None
    if kind == "INTEGER":
        return int(text)
    if kind == "REAL":
        return float(text)
    return _norm_time(text)


def _authorizer(action: int, arg1: Optional[str], arg2: Optional[str], _db: Optional[str], _src: Optional[str]) -> int:
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if (arg1 or "").lower() == TABLE else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_DENY if (arg2 or "").lower() in _DENY_FUNCS else sqlite3.SQLITE_OK
    if action in _ALLOWED or (_RECURSIVE is not None and action == _RECURSIVE):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _hint(exc: Exception) -> str:
    text = str(exc)
    for pattern, advice in _HINTS:
        m = pattern.search(text)
        if m:
            return advice % m.group(1) if "%s" in advice else advice
    return "本地 SQL 执行失败（SQLite 语法，表名 t）"


def _load(conn: sqlite3.Connection, columns: Sequence[str], rows: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    kinds = {c: infer_type([r.get(c) for r in rows]) for c in columns}
    decl = ", ".join('"%s" %s' % (c.replace('"', '""'), "TEXT" if kinds[c] == "TIME" else kinds[c]) for c in columns)
    conn.execute('CREATE TABLE %s (%s)' % (TABLE, decl or '"_" TEXT'))
    marks = ", ".join("?" for _ in columns)
    if columns:
        conn.executemany("INSERT INTO %s VALUES (%s)" % (TABLE, marks),
                         [tuple(_cast(r.get(c), kinds[c]) for c in columns) for r in rows])
    return kinds


_NOW_LITERAL = re.compile(r"'now'", re.I)
_LOCALTIME = re.compile(r"\s*,\s*'(?:localtime|utc)'", re.I)
_CURRENT = re.compile(r"\bcurrent_(timestamp|date|time)\b", re.I)


def mentions_now(sql: str) -> bool:
    return bool(_NOW_LITERAL.search(sql or "") or _CURRENT.search(sql or ""))


def with_db_now(sql: str, now_text: str) -> str:
    """本地 SQL 里的当前时刻换成库当前时刻:t 里的时间列是库时刻,SQLite 的 'now' 却是本机 UTC(容器时区常与库不同)。
    'now' → '库时刻';去掉紧跟的 'localtime' / 'utc' 修饰(库时刻已是库本地时间);CURRENT_TIMESTAMP / DATE / TIME 同样换掉。"""
    if not now_text:
        return sql
    out = _LOCALTIME.sub("", _NOW_LITERAL.sub("'%s'" % now_text, sql))
    parts = {"timestamp": now_text, "date": now_text[:10], "time": now_text[11:]}
    return _CURRENT.sub(lambda m: "'%s'" % parts[m.group(1).lower()], out)


def run(columns: Sequence[str], rows: Sequence[Dict[str, Any]], sql: str, now_text: str = "") -> LocalResult:
    """在内存 SQLite 里执行 sql(只读表 t)。now_text 给了时,'now' 等当前时刻按它算。不改入参。"""
    text = with_db_now((sql or "").strip().rstrip(";").strip(), now_text)
    if not text:
        raise LocalSqlError("本地 SQL 为空")
    conn = sqlite3.connect(":memory:")
    try:
        if hasattr(conn, "enable_load_extension"):
            conn.enable_load_extension(False)
        _load(conn, columns, rows)
        steps = {"n": 0}

        def _progress() -> int:
            steps["n"] += 1
            return 1 if steps["n"] * 1000 > MAX_STEPS else 0

        conn.set_progress_handler(_progress, 1000)
        conn.set_authorizer(_authorizer)
        try:
            cur = conn.execute(text)
            out_cols = tuple(d[0] for d in (cur.description or ()))
            out_rows = tuple(tuple(r) for r in cur.fetchall())
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise LocalSqlError("本地 SQL 计算量超出上限，已中止") from exc
            raise LocalSqlError("%s（SQLite 报错：%s）" % (_hint(exc), exc)) from exc
        except (sqlite3.Error, sqlite3.Warning, ValueError) as exc:   # 3.9 的「一次只能一条」是 Warning
            raise LocalSqlError("%s（SQLite 报错：%s）" % (_hint(exc), exc)) from exc
        if not out_cols:
            raise LocalSqlError("本地 SQL 没有返回结果集（只能写查询）")
        return LocalResult(out_cols, out_rows)
    finally:
        conn.close()


def column_types(columns: Sequence[str], rows: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    return {c: infer_type([r.get(c) for r in rows]) for c in columns}


def text_of(value: Any) -> str:
    """结果值 → 字符串(与 GRMP 结果一样全是字符串;NULL 写空串)。"""
    if value is None:
        return ""
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return format(value, ".15g")
    return str(value)


def as_text_rows(rows: Sequence[Sequence[Any]]) -> List[List[str]]:
    return [[text_of(v) for v in row] for row in rows]


def now_text() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
