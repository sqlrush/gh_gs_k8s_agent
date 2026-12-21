"""白名单通用回答(v1.7.1)· GaussDB 写法 → SQLite 写法的最小转换。

只覆盖白名单条目、宽口径条目与申请条目里常见的那些写法,不做完整的 SQL 解析:
  - 注释去掉;`x::类型` 与 `CAST(x AS 类型)` → pg_cast(x, '类型');`E'…'` → '…';
  - now() / current_timestamp / clock_timestamp() / localtimestamp / sysdate → pg_now();current_date → pg_today();
    current_database() / current_user / session_user → 字面量;
  - extract(字段 FROM 表达式) → pg_extract('字段', 表达式);interval '5 minutes' → 秒数;
  - 形如 'YYYY-MM-DD HH:MI[:SS]' 的字符串常量 → 时间数(时间在内存库里一律存成「本地时间距 1970-01-01 的秒数」,
    相减就是秒数,与 interval 的秒数可以直接加减、比较);
  - ILIKE → LIKE;IS [NOT] DISTINCT FROM → IS [NOT];string_agg → group_concat;FETCH FIRST n ROWS ONLY → LIMIT n;
  - pg_catalog. / dbe_perf. 前缀去掉;pg_query_audit('起', '止') → 表 pg_query_audit(窗口由调用方另取)。
函数垫片(to_char、date_trunc、pg_size_pretty、大小函数……)见 wl_generic.register_functions。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
from typing import List, Optional, Sequence, Tuple

EPOCH0 = _dt.datetime(1970, 1, 1)
SCHEMAS = ("pg_catalog", "dbe_perf", "snapshot")
# snapshot 模式下只有 WDR 快照表(snapshot、snap_*);别名恰好叫 snapshot 时「snapshot.snapshot_id」是取列,不剥
_SCHEMA_TABLES = {"snapshot": re.compile(r"^(?:snapshot|snap_\w+)$")}
NOW_WORDS = frozenset({"current_timestamp", "localtimestamp", "sysdate", "current_time"})
NOW_CALLS = frozenset({"now", "clock_timestamp", "statement_timestamp", "transaction_timestamp", "localtimestamp"})
_TS_LIT = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?$")
_INTERVAL = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*([a-z]+)?\s*$", re.I)
_UNIT_S = {"us": 1e-6, "microsecond": 1e-6, "microseconds": 1e-6, "ms": 1e-3, "millisecond": 1e-3,
           "milliseconds": 1e-3, "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0, "m": 60.0,
           "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0, "h": 3600.0, "hour": 3600.0,
           "hours": 3600.0, "d": 86400.0, "day": 86400.0, "days": 86400.0, "week": 604800.0, "weeks": 604800.0}
_TYPE_WORDS = frozenset({"double", "precision", "with", "without", "time", "zone", "varying", "character"})
_TOKEN = re.compile(r"""\s+|--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|"(?:[^"]|"")*"|::|<=|>=|<>|!=|\|\||[A-Za-z_][\w$]*|"""
                    r"""\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|.""", re.S)


class SqlShimError(ValueError):
    """转换不了的写法(由调用方转成执行失败)。"""


@dataclasses.dataclass(frozen=True)
class Tok:
    kind: str          # ws / str / qid / word / num / op
    text: str

    @property
    def low(self) -> str:
        return self.text.lower()


def ts_number(dt: _dt.datetime) -> float:
    return (dt.replace(tzinfo=None) - EPOCH0).total_seconds()


def number_ts(x: float) -> _dt.datetime:
    return EPOCH0 + _dt.timedelta(seconds=float(x))


def parse_ts_literal(text: str) -> Optional[_dt.datetime]:
    t = text.strip().replace("T", " ")
    if not _TS_LIT.match(t):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return _dt.datetime.strptime(t, fmt)
        except ValueError:
            continue
    return None


def interval_seconds(text: str) -> float:
    """'5 minutes' / '30 second' / '2 hours' → 秒;'01:30:00' 也认。认不出报 SqlShimError。"""
    t = text.strip().lower()
    if re.match(r"^\d{1,3}:\d{2}(:\d{2}(\.\d+)?)?$", t):
        parts = [float(p) for p in t.split(":")]
        return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0.0)
    total, rest = 0.0, t
    for m in re.finditer(r"(-?\d+(?:\.\d+)?)\s*([a-z]+)?", t):
        unit = (m.group(2) or "second").lower()
        if unit not in _UNIT_S:
            raise SqlShimError("interval 的单位认不出:%r" % text)
        total += float(m.group(1)) * _UNIT_S[unit]
        rest = rest.replace(m.group(0), "", 1)
    if rest.strip() or not t:
        raise SqlShimError("interval 写法认不出:%r" % text)
    return total


# -- 词法 -------------------------------------------------------------------------------------------

def lex(sql: str) -> List[Tok]:
    out: List[Tok] = []
    for m in _TOKEN.finditer(sql):
        s = m.group(0)
        if s.startswith("--") or s.startswith("/*"):
            out.append(Tok("ws", " "))
        elif s.isspace():
            out.append(Tok("ws", s))
        elif s.startswith("'"):
            out.append(Tok("str", s))
        elif s.startswith('"'):
            out.append(Tok("qid", s))
        elif re.match(r"[A-Za-z_]", s):
            out.append(Tok("word", s))
        elif re.match(r"\d", s):
            out.append(Tok("num", s))
        else:
            out.append(Tok("op", s))
    return out


def text_of(toks: Sequence[Tok]) -> str:
    return "".join(t.text for t in toks)


def str_value(tok: Tok) -> str:
    return tok.text[1:-1].replace("''", "'")


def _next(toks: Sequence[Tok], i: int) -> int:
    """i 之后第一个非空白记号的下标(没有返回 len)。"""
    j = i + 1
    while j < len(toks) and toks[j].kind == "ws":
        j += 1
    return j


def _prev(toks: Sequence[Tok], i: int) -> int:
    j = i - 1
    while j >= 0 and toks[j].kind == "ws":
        j -= 1
    return j


def match_paren(toks: Sequence[Tok], i: int) -> int:
    """toks[i] 是 '(':返回配对的 ')' 下标。"""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j].text == "(":
            depth += 1
        elif toks[j].text == ")":
            depth -= 1
            if depth == 0:
                return j
    raise SqlShimError("括号不配对")


def _open_of(toks: Sequence[Tok], close: int) -> int:
    depth = 0
    for j in range(close, -1, -1):
        if toks[j].text == ")":
            depth += 1
        elif toks[j].text == "(":
            depth -= 1
            if depth == 0:
                return j
    raise SqlShimError("括号不配对")


def split_args(toks: Sequence[Tok]) -> List[List[Tok]]:
    """括号内的记号(不含两端括号)按顶层逗号切开。"""
    out, cur, depth = [], [], 0
    for t in toks:
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        if t.text == "," and depth == 0:
            out.append(cur)
            cur = []
        else:
            cur.append(t)
    out.append(cur)
    return out


# -- 转换 -------------------------------------------------------------------------------------------

def _w(text: str) -> Tok:
    return Tok("word", text)


def _o(text: str) -> Tok:
    return Tok("op", text)


def _s(text: str) -> Tok:
    return Tok("str", "'%s'" % text.replace("'", "''"))


def _n(value: float) -> Tok:
    return Tok("num", repr(float(value)))


def _call(name: str, args: Sequence[Sequence[Tok]]) -> List[Tok]:
    out: List[Tok] = [_w(name), _o("(")]
    for i, a in enumerate(args):
        if i:
            out.append(_o(","))
        out.extend(a)
    return out + [_o(")")]


def _estrings(toks: List[Tok]) -> List[Tok]:
    out: List[Tok] = []
    for i, t in enumerate(toks):
        if t.kind == "word" and t.low == "e" and i + 1 < len(toks) and toks[i + 1].kind == "str":
            continue
        out.append(t)
    return out


def _schema_prefix(toks: Sequence[Tok], i: int) -> bool:
    t = toks[i]
    if not (t.kind == "word" and t.low in SCHEMAS and i + 2 < len(toks) and toks[i + 1].text == "."
            and toks[i + 2].kind == "word"):
        return False
    tables = _SCHEMA_TABLES.get(t.low)
    return tables is None or bool(tables.match(toks[i + 2].low))


def _schemas(toks: List[Tok]) -> List[Tok]:
    out: List[Tok] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if _schema_prefix(toks, i):
            i += 2
            continue
        out.append(t)
        i += 1
    return out


def _is_call(toks: Sequence[Tok], i: int) -> bool:
    j = _next(toks, i)
    return j < len(toks) and toks[j].text == "("


def _specials(toks: List[Tok], db: str, user: str) -> List[Tok]:
    """当前时刻、当前库、当前用户这几个随环境取值的写法。"""
    out: List[Tok] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        low = t.low if t.kind == "word" else ""
        if low in NOW_CALLS and _is_call(toks, i) and _next(toks, _next(toks, i)) < len(toks) \
                and toks[_next(toks, _next(toks, i))].text == ")":
            out += [_w("pg_now"), _o("("), _o(")")]
            i = _next(toks, _next(toks, i)) + 1
            continue
        if low in NOW_WORDS and not _is_call(toks, i):
            out += [_w("pg_now"), _o("("), _o(")")]
        elif low == "current_date" and not _is_call(toks, i):
            out += [_w("pg_today"), _o("("), _o(")")]
        elif low == "current_database" and _is_call(toks, i):
            out.append(_s(db))
            i = _next(toks, _next(toks, i)) + 1
            continue
        elif low in ("current_user", "session_user") and not _is_call(toks, i):
            out.append(_s(user))
        else:
            out.append(t)
        i += 1
    return out


def _extracts(toks: List[Tok]) -> List[Tok]:
    i = 0
    toks = list(toks)
    while i < len(toks):
        t = toks[i]
        if t.kind == "word" and t.low == "extract" and _is_call(toks, i):
            o = _next(toks, i)
            c = match_paren(toks, o)
            inner = [x for x in toks[o + 1:c]]
            words = [k for k, x in enumerate(inner) if x.kind == "word"]
            if len(words) < 2 or inner[words[1]].low != "from":
                raise SqlShimError("extract 写法认不出")
            field, expr = inner[words[0]].low, inner[words[1] + 1:]
            toks = toks[:i] + _call("pg_extract", [[_s(field)], expr]) + toks[c + 1:]
        i += 1
    return toks


def _intervals(toks: List[Tok]) -> List[Tok]:
    out: List[Tok] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        j = _next(toks, i)
        if t.kind == "word" and t.low == "interval" and j < len(toks) and toks[j].kind == "str":
            out.append(_n(interval_seconds(str_value(toks[j]))))
            i = j + 1
            continue
        out.append(t)
        i += 1
    return out


def _cast_type(toks: Sequence[Tok], i: int) -> Tuple[str, int]:
    """toks[i] 起的类型名(可多词、可带 (n[,m]) 与 []):返回 (类型文字, 类型之后的下标)。"""
    j = i
    while j < len(toks) and toks[j].kind == "ws":
        j += 1
    if j >= len(toks) or toks[j].kind not in ("word", "qid"):
        raise SqlShimError("类型名认不出")
    words, k = [toks[j].low.strip('"')], j + 1
    while True:
        n = _next(toks, k - 1)
        if n < len(toks) and toks[n].kind == "word" and toks[n].low in _TYPE_WORDS:
            words.append(toks[n].low)
            k = n + 1
            continue
        if n < len(toks) and toks[n].text == "(" and words[-1] not in ("with", "without"):
            k = match_paren(toks, n) + 1
            continue
        if n + 1 < len(toks) and toks[n].text == "[" and toks[n + 1].text == "]":
            words.append("[]")
            k = n + 2
            continue
        return " ".join(words), k


def _operand_start(toks: Sequence[Tok], end: int) -> int:
    j = end
    if toks[j].text == ")":
        j = _open_of(toks, j)
        p = _prev(toks, j)
        if p >= 0 and toks[p].kind == "word" and toks[p].low not in ("in", "and", "or", "not", "select", "on",
                                                                       "where", "when", "then", "else", "by"):
            j = p
    p = _prev(toks, j)
    while p >= 1 and toks[p].text == "." and toks[p - 1].kind in ("word", "qid"):
        j = p - 1
        p = _prev(toks, j)
    return j


def _casts(toks: List[Tok]) -> List[Tok]:
    toks = list(toks)
    while True:
        idx = next((i for i, t in enumerate(toks) if t.text == "::"), None)
        if idx is None:
            return toks
        end = _prev(toks, idx)
        if end < 0:
            raise SqlShimError(":: 前面没有表达式")
        start = _operand_start(toks, end)
        typ, after = _cast_type(toks, idx + 1)
        toks = toks[:start] + _call("pg_cast", [toks[start:end + 1], [_s(typ)]]) + toks[after:]


def _cast_calls(toks: List[Tok]) -> List[Tok]:
    toks = list(toks)
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.kind == "word" and t.low == "cast" and _is_call(toks, i):
            o = _next(toks, i)
            c = match_paren(toks, o)
            depth, at = 0, None
            for k in range(o + 1, c):
                depth += {"(": 1, ")": -1}.get(toks[k].text, 0)
                if depth == 0 and toks[k].kind == "word" and toks[k].low == "as":
                    at = k
            if at is None:
                raise SqlShimError("CAST 写法认不出")
            typ, _ = _cast_type(toks[:c], at + 1)
            toks = toks[:i] + _call("pg_cast", [toks[o + 1:at], [_s(typ)]]) + toks[c + 1:]
        i += 1
    return toks


def _literals(toks: List[Tok]) -> List[Tok]:
    out: List[Tok] = []
    for t in toks:
        dt = parse_ts_literal(str_value(t)) if t.kind == "str" else None
        out.append(_n(ts_number(dt)) if dt is not None else t)
    return out


def _keywords(toks: List[Tok]) -> List[Tok]:
    words = [(i, t.low) for i, t in enumerate(toks) if t.kind == "word"]
    out = list(toks)
    for k, (i, low) in enumerate(words):
        nxt = [w for _, w in words[k + 1:k + 4]]
        if low == "ilike":
            out[i] = _w("LIKE")
        elif low == "string_agg":
            out[i] = _w("group_concat")
        elif low == "is" and nxt[:3] == ["not", "distinct", "from"]:
            for j, _w2 in words[k + 1:k + 4]:
                out[j] = Tok("ws", " ")
        elif low == "is" and nxt[:2] == ["distinct", "from"]:
            out[words[k + 1][0]], out[words[k + 2][0]] = _w("NOT"), Tok("ws", " ")
    return out


# PostgreSQL 里能直接当列名、SQLite 里是保留字的(pg_prepared_xacts.transaction 等):加双引号
SQLITE_RESERVED_COLUMNS = frozenset({"transaction", "nothing"})


def _quote_reserved(toks: List[Tok]) -> List[Tok]:
    return [Tok("qid", '"%s"' % t.low) if t.kind == "word" and t.low in SQLITE_RESERVED_COLUMNS else t for t in toks]


def _fetch_first(toks: List[Tok]) -> List[Tok]:
    t = text_of(toks)
    t2 = re.sub(r"\bfetch\s+(?:first|next)\s+(\d+)\s+rows?\s+only\b", r"LIMIT \1", t, flags=re.I)
    return lex(t2) if t2 != t else toks


def audit_call(toks: List[Tok]) -> Tuple[List[Tok], Optional[Tuple[str, str]]]:
    """pg_query_audit('起', '止'[, 目录]) → 表 pg_query_audit,返回 (记号, (起, 止) 的原文)。"""
    for i, t in enumerate(toks):
        if t.kind == "word" and t.low == "pg_query_audit" and _is_call(toks, i):
            o = _next(toks, i)
            c = match_paren(toks, o)
            args = [[x for x in a if x.kind == "str"] for a in split_args(toks[o + 1:c])]
            if len(args) < 2 or not args[0] or not args[1]:
                raise SqlShimError("pg_query_audit 的起止时间要写成字符串常量")
            return toks[:i] + [_w("pg_query_audit")] + toks[c + 1:], (str_value(args[0][0]), str_value(args[1][0]))
    return toks, None


def translate(sql: str, db: str, user: str) -> Tuple[str, Optional[Tuple[str, str]]]:
    """GaussDB 写法 → SQLite 写法;同时返回 pg_query_audit 的起止(没有为 None)。"""
    toks = _estrings(lex(sql.strip().rstrip(";")))
    toks, audit = audit_call(toks)
    for step in (_schemas, lambda x: _specials(x, db, user), _extracts, _intervals, _cast_calls, _casts,
                 _literals, _keywords, _quote_reserved, _fetch_first):
        toks = step(toks)
    return text_of(toks).strip().rstrip(";"), audit


# -- 数据来源 -----------------------------------------------------------------------------------------

_STOP = frozenset({"where", "group", "order", "limit", "join", "left", "right", "inner", "outer", "full", "cross",
                   "on", "union", "having", "offset", "window", "fetch", "natural", "using", "intersect", "except"})


def _ref_at(toks: Sequence[Tok], i: int) -> Tuple[Optional[str], int]:
    """toks[i] 起的一个表引用:返回 (名字或 None(子查询 / 函数), 引用之后的下标)。"""
    j = i if i < len(toks) and toks[i].kind != "ws" else _next(toks, i - 1 if i else -1)
    if j >= len(toks):
        return None, j
    if toks[j].text == "(":
        return None, match_paren(toks, j) + 1
    if toks[j].kind not in ("word", "qid"):
        return None, j + 1
    name, k = toks[j].low.strip('"'), j + 1
    while k + 1 < len(toks) and toks[k].text == "." and toks[k + 1].kind in ("word", "qid"):
        name, k = toks[k + 1].low.strip('"'), k + 2
    if k < len(toks) and toks[k].text == "(":
        return None, match_paren(toks, k) + 1
    return name, k


def _skip_alias(toks: Sequence[Tok], k: int) -> int:
    """表引用之后的 [AS] 别名:返回别名之后第一个非空白记号的下标。"""
    n = _next(toks, k - 1)
    if n < len(toks) and toks[n].kind == "word" and toks[n].low == "as":
        n = _next(toks, n)
    if n < len(toks) and toks[n].kind in ("word", "qid") and toks[n].low not in _STOP:
        n = _next(toks, n)
    return n


def _from_list(toks: Sequence[Tok], i: int) -> List[str]:
    out: List[str] = []
    while True:
        name, k = _ref_at(toks, _next(toks, i))
        if name:
            out.append(name)
        n = _skip_alias(toks, k)
        if n < len(toks) and toks[n].text == ",":
            i = n
            continue
        return out


def cte_names(toks: Sequence[Tok]) -> List[str]:
    words = [(i, t) for i, t in enumerate(toks) if t.kind != "ws"]
    if not words or words[0][1].low != "with":
        return []
    out, k = [], 1
    if k < len(words) and words[k][1].low == "recursive":
        k += 1
    while k < len(words):
        out.append(words[k][1].low.strip('"'))
        o = next((i for i, t in words[k:] if t.text == "("), None)
        if o is None:
            break
        c = match_paren(toks, o)
        rest = [x for x in words if x[0] > c]
        if not rest or rest[0][1].text != ",":
            break
        k = words.index(rest[0]) + 1
    return out


def relations(sql: str) -> Tuple[List[str], List[str]]:
    """转换后的正文里 FROM / JOIN 引用的表名(去掉模式前缀,小写)与 CTE 名。"""
    toks = lex(sql)
    refs: List[str] = []
    for i, t in enumerate(toks):
        if t.kind == "word" and t.low == "from":
            refs += _from_list(toks, i)
        elif t.kind == "word" and t.low == "join":
            name, _ = _ref_at(toks, _next(toks, i))
            if name:
                refs.append(name)
    return refs, cte_names(toks)


def ts_literals(sql: str) -> List[_dt.datetime]:
    """正文里形如时间的字符串常量(替换参数之后),取时段类视图的窗口用。"""
    return [dt for dt in (parse_ts_literal(str_value(t)) for t in lex(sql) if t.kind == "str") if dt is not None]
