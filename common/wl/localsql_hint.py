"""超集可用的候选:按草稿给一条建议的本地 SQL(SQLite 语法,表名 t)。

只做最常见的改写:去掉表名前缀、去掉 ::类型、now() 换成 datetime('now')(执行时按库当前时刻算)、ILIKE 换成 LIKE。
条件里还有 SQLite 不认的写法(interval、正则匹配、EXTRACT …)时,那一段不放进建议,并在末尾用注释说明。
"""
from __future__ import annotations

import re
from typing import List, Optional

_CAST = re.compile(r"::\s*[A-Za-z_][A-Za-z0-9_ ]*(\(\s*\d+(\s*,\s*\d+)?\s*\))?")
_NOW = re.compile(r"\bnow\(\)", re.I)
_ILIKE = re.compile(r"\bilike\b", re.I)
_PG_ONLY = re.compile(r"\binterval\b|\bextract\s*\(|~|\bdate_trunc\s*\(|\bto_char\s*\(|\bage\s*\(|\{\{", re.I)


def to_sqlite(text: str) -> str:
    out = _CAST.sub("", text or "")
    out = _NOW.sub("datetime('now')", out)                 # 执行时 'now' 换成库当前时刻
    return _ILIKE.sub("LIKE", out).strip()


def local_hint(draft, entry) -> str:
    """草稿 → 建议的本地 SQL。草稿认不出时给 SELECT * FROM t。"""
    if draft is None or not draft.ok:
        return "SELECT * FROM t"
    select = to_sqlite(draft.clause("select")) or "*"
    parts: List[str] = ["SELECT %s FROM t" % (select if not _PG_ONLY.search(select) else "*")]
    skipped: List[str] = []
    bound = {c.lower() for _p, cols in entry.parsed.param_filters for c in cols}
    where = _local_where(draft.clause("where"), bound)
    if where:
        if _PG_ONLY.search(where):
            skipped.append("WHERE")
        else:
            parts.append("WHERE " + where)
    for name, word in (("group", "GROUP BY"), ("having", "HAVING"), ("order", "ORDER BY"), ("limit", "LIMIT")):
        text = to_sqlite(draft.clause(name))
        if not text:
            continue
        if _PG_ONLY.search(text):
            skipped.append(word)
        else:
            parts.append("%s %s" % (word, text))
    hint = " ".join(parts)
    return hint + ("  -- %s 里有 SQLite 不支持的写法，请改写后再加" % "、".join(skipped) if skipped else "")


def _local_where(where: str, bound: set) -> Optional[str]:
    """条目已经按参数过滤过的条件不再重复写进本地 SQL(只处理用 AND 连起来的简单条件)。"""
    text = to_sqlite(where)
    if not text:
        return None
    conds = re.split(r"\s+AND\s+", text, flags=re.I)
    if re.search(r"\bOR\b|\bBETWEEN\b", text, re.I):
        return text
    keep = [c for c in conds if not _bound_condition(c, bound)]
    return " AND ".join(keep) or None


def _bound_condition(cond: str, bound: set) -> bool:
    m = re.match(r"\s*\(?\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:<>|!=|>=|<=|=|>|<|LIKE\b|IN\b)", cond, re.I)
    return bool(m) and m.group(1).lower() in bound
