"""白名单通用回答(v1.7.1):没有专门投影器的额外条目(本行样例、宽口径 adhoc.*、按申请导入的 ext.*)怎么回答。

    按正文认出数据来源视图 → 从 model/wl_views 取这些视图此刻的全量行 → 灌进内存 SQLite
    → 执行替换参数、转成 SQLite 写法(wl_sql)后的正文 → 列名与取值还原成真库经中间件取回的样子。

内存库里时间一律存成「本地时间距 1970-01-01 的秒数」:相减就是秒数,和 interval 的秒数能直接比较;取回后按列名
(各视图的时间列)还原成时间,渲染成 timestamptz 经驱动的写法(…+08:00)。布尔同理按列名还原。
认不出数据来源、或本地执行出错时抛 WlAnswerError(由 mock 按执行失败回给调用方;报错文字是数据库口吻)。
内存库装好数据后只许读:授权回调拒绝写表、ATTACH、PRAGMA。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import decimal
import json
import math
import re
import sqlite3
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import formatting, wl_sql
from .model import wl_columns, wl_views
from .model.wl_views_tbl import database_size, relation_size

_READ_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                           getattr(sqlite3, "SQLITE_RECURSIVE", 33)})
_ENCODINGS = {0: "SQL_ASCII", 6: "UTF8", 7: "UTF8", 37: "GBK"}
_NO_COLUMN = re.compile(r"no such column: (?:\w+\.)?(\w+)")
_NO_TABLE = re.compile(r"no such table: (\w+)")


class WlAnswerError(Exception):
    """通用回答答不了(不是 ExecError:mock 在行方模式下统一回「执行失败」)。"""


@dataclasses.dataclass(frozen=True)
class Answer:
    columns: List[str]
    rows: List[Dict[str, Any]]
    formats: Dict[str, formatting.ColumnFormat]


def _db_error(msg: str) -> WlAnswerError:
    return WlAnswerError("ERROR:  %s" % msg)


# -- 取值 ----------------------------------------------------------------------------------------

def to_sqlite(value: Any) -> Any:
    if isinstance(value, _dt.datetime):
        return wl_sql.ts_number(value)
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _as_ts(v: Any) -> Any:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            return wl_sql.number_ts(v)
        except (OverflowError, ValueError):
            return v
    return v


def _num(x: Any) -> Optional[float]:
    if x is None:
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# -- 函数垫片 --------------------------------------------------------------------------------------

def _to_char(x: Any, fmt: Any) -> Optional[str]:
    if x is None or fmt is None:
        return None
    if isinstance(x, (int, float)):
        dt = wl_sql.number_ts(x)
        repl = [("YYYY", "%Y"), ("MM", "%m"), ("DD", "%d"), ("HH24", "%H"), ("HH12", "%I"), ("MI", "%M"),
                ("SS", "%S"), ("US", "%f"), ("MS", "{ms}")]
        out = str(fmt)
        for a, b in repl:
            out = out.replace(a, b)
        return dt.strftime(out).replace("{ms}", "%03d" % (dt.microsecond // 1000))
    return str(x)


def _date_trunc(unit: Any, x: Any) -> Optional[float]:
    v = _num(x)
    if v is None:
        return None
    step = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}.get(str(unit).lower())
    if step is None:
        dt = wl_sql.number_ts(v)
        if str(unit).lower() == "month":
            return wl_sql.ts_number(dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        raise ValueError("date_trunc unit %r" % unit)
    return math.floor(v / step) * step


def _extract(field: Any, x: Any) -> Optional[float]:
    v = _num(x)
    if v is None:
        return None
    f = str(field).lower()
    if f == "epoch":
        return v
    dt = wl_sql.number_ts(v)
    parts = {"year": dt.year, "month": dt.month, "day": dt.day, "hour": dt.hour, "minute": dt.minute,
             "second": dt.second + dt.microsecond / 1e6, "dow": (dt.weekday() + 1) % 7}
    if f not in parts:
        raise ValueError("extract field %r" % field)
    return float(parts[f])


def size_pretty(n: Any) -> Optional[str]:
    """pg_size_pretty 的取整规则(10 倍阈值、四舍五入到整数)。"""
    v = _num(n)
    if v is None:
        return None
    size, limit = int(v), 10 * 1024
    if abs(size) < limit:
        return "%d bytes" % size
    size >>= 9
    for unit in ("kB", "MB", "GB", "TB"):
        if abs(size) < limit * 2 or unit == "TB":
            return "%d %s" % ((size + 1) // 2, unit)
        size >>= 10
    return None


def _cast(x: Any, typ: Any) -> Any:
    if x is None:
        return None
    t = str(typ).lower()
    if t.startswith(("int", "bigint", "smallint", "oid", "xid")):
        v = _num(x)
        return None if v is None else int(math.floor(abs(v) + 0.5)) * (1 if v >= 0 else -1)
    if t.startswith(("numeric", "decimal", "float", "double", "real")):
        return _num(x)
    if t == "interval":
        return wl_sql.interval_seconds(str(x)) if isinstance(x, str) else _num(x)
    if t.startswith("timestamp") or t == "date":
        return wl_sql.ts_number(wl_sql.parse_ts_literal(x)) if isinstance(x, str) and wl_sql.parse_ts_literal(x) else x
    if t in ("bool", "boolean"):
        return 1 if str(x).lower() in ("1", "t", "true", "on", "yes") else 0
    return str(x) if not isinstance(x, float) or not x.is_integer() else str(int(x))


def _concat(*args: Any) -> str:
    return "".join("" if a is None else str(a) for a in args)


def _extreme(pick: Callable) -> Callable:
    def fn(*args: Any) -> Any:
        vals = [a for a in args if a is not None]
        return pick(vals) if vals else None
    return fn


def _regexp_replace(s: Any, pat: Any, rep: Any, flags: Any = "") -> Optional[str]:
    if s is None:
        return None
    return re.sub(str(pat), str(rep), str(s), count=0 if "g" in str(flags or "") else 1)


def register_functions(conn: sqlite3.Connection, st) -> None:
    now = wl_sql.ts_number(st.local(st.self_view.xact_start or st.t))
    today = wl_sql.ts_number(st.local(st.t).replace(hour=0, minute=0, second=0, microsecond=0))
    fns: Mapping[str, Tuple[int, Callable]] = {
        "pg_now": (0, lambda: now), "pg_today": (0, lambda: today), "pg_cast": (2, _cast),
        "pg_extract": (2, _extract), "date_part": (2, _extract), "to_char": (2, _to_char),
        "date_trunc": (2, _date_trunc), "pg_size_pretty": (1, size_pretty),
        "pg_encoding_to_char": (1, lambda e: _ENCODINGS.get(int(e), "UTF8") if e is not None else None),
        "pg_database_size": (1, lambda k: database_size(st, k)),
        "pg_total_relation_size": (1, lambda o: relation_size(st, o, "total")),
        "pg_relation_size": (1, lambda o: relation_size(st, o, "relation")),
        "pg_table_size": (1, lambda o: relation_size(st, o, "table")),
        "pg_indexes_size": (1, lambda o: relation_size(st, o, "indexes")),
        "pg_is_in_recovery": (0, lambda: 1 if st.is_standby else 0),
        "version": (0, lambda: st.model.identity.version), "host": (1, lambda a: a),
        "left": (2, lambda s, n: None if s is None else str(s)[:int(n)]),
        "right": (2, lambda s, n: None if s is None else str(s)[-int(n):] if int(n) else ""),
        "floor": (1, lambda x: None if x is None else math.floor(float(x))),
        "ceil": (1, lambda x: None if x is None else math.ceil(float(x))),
        "ceiling": (1, lambda x: None if x is None else math.ceil(float(x))),
        "power": (2, lambda a, b: None if a is None or b is None else float(a) ** float(b)),
        "sqrt": (1, lambda x: None if x is None else math.sqrt(float(x))),
        "split_part": (3, lambda s, d, n: None if s is None else (str(s).split(str(d)) + [""] * int(n))[int(n) - 1]),
        "btrim": (1, lambda s: None if s is None else str(s).strip()),
        "regexp_replace": (-1, _regexp_replace),
    }
    for name, (narg, fn) in fns.items():
        conn.create_function(name, narg, fn)
    for name, fn in (("concat", _concat), ("greatest", _extreme(max)), ("least", _extreme(min))):
        conn.create_function(name, -1, fn)


# -- 回答 ------------------------------------------------------------------------------------------

def _window(st, sql: str, audit: Optional[Tuple[str, str]]) -> Tuple[float, float]:
    """时段类视图的窗口(场景秒):pg_query_audit 取它的起止,其余取正文里时间常量的最早、最晚;没有就取近 2 小时。"""
    if audit is not None:
        pts = [wl_sql.parse_ts_literal(x) for x in audit]
        if None in pts:
            raise _db_error("invalid input syntax for type timestamp with time zone")
    else:
        pts = wl_sql.ts_literals(sql)
    if not pts:
        return st.t - wl_views.DEFAULT_WINDOW_S, st.t
    secs = sorted(st.scene_of(p) for p in pts)
    return secs[0], max(secs[-1], secs[0])


def _needed(st, sql: str) -> List[str]:
    """要装进内存库的视图:FROM / JOIN 引用的(认不出就报「表不存在」),再加正文里出现的其他已知视图名
    (逗号接在 JOIN … ON 之后这类 FROM 写法,引用解析不一定认得出)。"""
    refs, ctes = wl_sql.relations(sql)
    words = [t.low for t in wl_sql.lex(sql) if t.kind == "word" and wl_views.known(t.low)]
    out = []
    for r in refs + words:
        if r in ctes or r in out:
            continue
        if not wl_views.known(r):
            raise _db_error('relation "%s" does not exist' % r)
        out.append(r)
    return out


def _load(conn: sqlite3.Connection, st, views: Sequence[str], ctx: wl_views.ViewCtx) -> None:
    for v in views:
        cols = wl_columns.names(v)
        conn.execute("CREATE TABLE %s (%s)" % (v, ", ".join('"%s"' % c for c in cols)))
        data = [[to_sqlite(r[c]) for c in cols] for r in wl_views.rows(st, v, ctx)]
        if data:
            conn.executemany("INSERT INTO %s VALUES (%s)" % (v, ", ".join("?" * len(cols))), data)


def _read_only(action: int, *_args: Any) -> int:
    return sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY


def _pg_name(name: str) -> str:
    """SQLite 给未起别名的表达式用原文当列名;换成 PostgreSQL 的叫法(函数名 / 列名 / ?column?)。"""
    n = name.strip()
    if re.fullmatch(r'"[^"]+"', n):
        return n.strip('"')
    if "(" not in n:
        return n.split(".")[-1].lower()
    m = re.match(r"\s*pg_cast\(\s*(?:\w+\.)?(\w+)\s*,", n)
    if m:
        return m.group(1).lower()
    fn = n.split("(", 1)[0].strip().lower()
    return {"pg_now": "now", "pg_extract": "date_part", "pg_today": "date", "group_concat": "string_agg"}.get(
        fn, fn if re.fullmatch(r"\w+", fn) else "?column?")


_TS_EXPR = re.compile(r"^(?:(?:min|max|coalesce)\s*\(\s*(?:\w+\.)?(\w+)\s*\)|pg_now\(\)|date_trunc\s*\(.*\))$",
                      re.I | re.S)
_ALIAS = re.compile(r"\s+as\s+\"?(\w+)\"?\s*$", re.I)


def ts_aliases(sql: str) -> frozenset:
    """最外层输出里「取的是时间」的表达式列(min / max / coalesce 一个时间列、now()、date_trunc)的别名。"""
    from common.grmp.stale import _select_items       # 与 backend 认输出列同一个切法
    out = set()
    for item in _select_items(sql) or []:
        m = _ALIAS.search(item)
        if m is None:
            continue
        e = _TS_EXPR.match(item[:m.start()].strip())
        if e is not None and (e.group(1) is None or e.group(1).lower() in wl_columns.TS_NAMES):
            out.add(m.group(1).lower())
    return frozenset(out)


def date_aliases(sql: str) -> frozenset:
    """最外层输出里 current_date(转换后是 pg_today())的别名:按日期输出。"""
    from common.grmp.stale import _select_items
    out = set()
    for item in _select_items(sql) or []:
        m = _ALIAS.search(item)
        if m is not None and re.fullmatch(r"\s*pg_today\(\)\s*", item[:m.start()]):
            out.add(m.group(1).lower())
    return frozenset(out)


def _convert(cols: Sequence[str], rows: Sequence[Sequence[Any]], ts_cols: frozenset,
             date_cols: frozenset = frozenset()) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        row = {}
        for c, v in zip(cols, r):
            if c in date_cols and isinstance(v, (int, float)):
                v = wl_sql.number_ts(v).date()
            elif c in ts_cols:
                v = _as_ts(v)
            elif c in wl_columns.BOOL_NAMES and v in (0, 1) and not isinstance(v, float):
                v = bool(v)
            row[c] = v
        out.append(row)
    return out


def _run(conn: sqlite3.Connection, sql: str) -> Tuple[List[str], List[Tuple[Any, ...]]]:
    quoted = set(re.findall(r'\bas\s+"([^"]+)"', sql, re.I))       # 带双引号的别名保持原样(不折成小写)
    try:
        cur = conn.execute(sql)
        names = [d[0] if d[0] in quoted else _pg_name(d[0]) for d in cur.description or []]
        return names, cur.fetchall()
    except sqlite3.Error as exc:
        msg = str(exc)
        m = _NO_COLUMN.search(msg) or _NO_TABLE.search(msg)
        if m is not None:
            what = "column" if m.re is _NO_COLUMN else "relation"
            raise _db_error('%s "%s" does not exist' % (what, m.group(1))) from exc
        raise _db_error("syntax error or unsupported expression") from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise _db_error("invalid input syntax") from exc


def answer(st, sql: str) -> Answer:
    """替换过参数的正文在此刻的结果(列名、行、时间列的格式)。"""
    try:
        text, audit = wl_sql.translate(sql, st.db, st.model.identity.grmp_user)
    except wl_sql.SqlShimError as exc:
        raise _db_error("syntax error at or near \"%s\"" % str(exc)[:40]) from exc
    views = _needed(st, text)
    ctx = wl_views.ViewCtx(window=_window(st, sql, audit))
    conn = sqlite3.connect(":memory:")
    try:
        register_functions(conn, st)
        _load(conn, st, views, ctx)
        conn.set_authorizer(_read_only)
        cols, raw = _run(conn, text)
    finally:
        conn.close()
    if not cols:
        raise _db_error("query has no result columns")
    dates = date_aliases(text)
    ts_cols = frozenset((wl_columns.TS_NAMES | ts_aliases(text)) - dates)
    fmts = {c: formatting.ColumnFormat(c, "ts_tz") for c in cols if c in ts_cols}
    return Answer(columns=cols, rows=_convert(cols, raw, ts_cols, dates), formats=fmts)
