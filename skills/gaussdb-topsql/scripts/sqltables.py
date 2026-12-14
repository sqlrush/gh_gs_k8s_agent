"""QUERY 列截断时补「涉及的表」(1.6.2)。

**为什么要补。** QUERY 只截到 80 字(取数脚本里 LEFT(…, 80)),长 SELECT 常常正好断在 FROM 之后 —— 列名占满了 80 字,
看不到表名,读榜的人就点不出被全表扫的是哪张表,只能再按 sql_id 取全文。

**全文从哪来。** 排除系统 SQL 时已按 sql_id 补取过全文的直接用(syssql.full_text_lookup 记在 texts 里);判定缓存命中、
这次没补过的,榜上的截断行再按 sql_id 补一次,最多 TABLE_LOOKUPS_MAX 次(只补榜上的,榜本身就这么长)。
取不到全文、或取到的不比 QUERY 长的,不补 —— 不拿截断的半句去猜。

**表名怎么解析。** 复用 common/sqlqualify.py 的切词与「表位置」判断:FROM / JOIN / UPDATE / INSERT INTO / DELETE FROM /
MERGE INTO / USING 后面的名字,FROM 列表里逗号后的项;子查询、CTE 名、函数调用、EXTRACT(… FROM 列) 之类都不算表。
sqlqualify 只收不带 schema 的名字(它是给不带 schema 的表补 schema 用的),所以先把「schema.表」合成一个标识符交给它,
收回来再拆开 —— 带 schema 的保留 schema。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Callable, Dict, Iterable, Optional, Tuple

from common import sqlqualify

TABLE_LOOKUPS_MAX = 20      # 判定缓存命中时为榜上截断行补全文的上限(一次一个中间件往返)
TABLES_SHOWN = 6            # QUERY 后面最多列几张表,多的写「等 N 张」(JSON 里给全)
_DOT = "__q9dot9__"         # 合成标识符里代替「.」的记号(SQL 里不会有这个名字)
_PLAIN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def tables_in(sql_text: Optional[str]) -> Tuple[str, ...]:
    """SQL 正文里表位置上的名字(按出现顺序去重;不带引号的折小写,带 schema 的保留 schema)。切词失败返回空元组。"""
    text = str(sql_text or "")
    if not text.strip():
        return ()
    try:
        merged = _merge_dotted(list(sqlqualify._tokens(text)))
        names = sqlqualify.unqualified_tables(merged)
    except (AssertionError, ValueError, IndexError):
        return ()
    out = []
    for raw in names:
        name = _unquote(raw).replace(_DOT, ".")
        if name and name not in out:
            out.append(name)
    return tuple(out)


def _merge_dotted(toks: list) -> str:
    """`a.b` / `"A"."b"` / `a.b.c` 合成一个标识符(各段之间换成 _DOT);带引号的段里有特殊字符时不合,原样留着。"""
    out, i = [], 0
    while i < len(toks):
        parts, j = _dotted_chain(toks, i)
        if len(parts) > 1:
            out.append(_DOT.join(parts))
            i = j
        else:
            out.append(toks[i][1])
            i += 1
    return "".join(out)


def _dotted_chain(toks: list, i: int):
    """从 toks[i] 起的「名字 . 名字 …」链:返回 (各段, 链之后的位置);不是链时各段只有一个或为空。"""
    parts, j = [], i
    while j < len(toks):
        part = _part(toks[j])
        if part is None:
            break
        parts.append(part)
        j += 1
        if j + 1 < len(toks) and toks[j] == ("punct", ".") and _part(toks[j + 1]) is not None:
            j += 1
            continue
        break
    return parts, j


def _part(tok) -> Optional[str]:
    kind, value = tok
    if kind == "ident":
        return value.lower()
    if kind == "qident" and _PLAIN_RE.match(value[1:-1]):
        return value[1:-1]
    return None


def _unquote(raw: str) -> str:
    if raw[:1] == '"' and raw[-1:] == '"':
        return raw[1:-1].replace('""', '"')
    return raw.lower() if _DOT not in raw else raw


def for_rows(rows: Iterable, lookup: Optional[Callable], shown_chars: int) -> Dict[str, Tuple[str, ...]]:
    """sql_id → 涉及的表。没截断的行按 QUERY 本身解析;截断的行按全文解析,取不到全文的是空元组。"""
    out: Dict[str, Tuple[str, ...]] = {}
    budget = TABLE_LOOKUPS_MAX
    for row in rows:
        sid, query = str(getattr(row, "sql_id", "")), str(getattr(row, "query", "") or "")
        if len(query) < shown_chars:
            out[sid] = tables_in(query)
            continue
        known = getattr(lookup, "texts", {}) if lookup is not None else {}
        whole = known.get(sid) if sid in known else None
        if sid not in known and lookup is not None and budget > 0:
            budget -= 1
            whole = lookup(sid)
        out[sid] = tables_in(whole) if whole and len(str(whole)) > len(query) else ()
    return out


def suffix(tables: Tuple[str, ...]) -> str:
    """QUERY 后面附的「〔表：a、b〕」;没有表返回空串。"""
    if not tables:
        return ""
    shown = "、".join(tables[:TABLES_SHOWN])
    more = "等 %d 张" % len(tables) if len(tables) > TABLES_SHOWN else ""
    return "〔表：%s%s〕" % (shown, more)
