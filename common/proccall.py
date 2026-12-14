"""这条 SQL 是不是在调用存储过程 / 表函数(2026-11-30)。

`select * from pkg.f(...)`、`select s.f(...)`、`call s.p(...)`:耗时在过程里面执行的 SQL 上,SQL 调优只看得到
「一次函数调用」,看不到里面;经中间件取数时还会因为参数位是一次调用而只回「执行失败」(2026-11-28 现场)。
这类交给存储过程调优。

只认**带限定名**(schema.f、pkg.f、schema.pkg.f)而且不在系统 schema 下的调用 —— 不带限定名的可能是内置函数
(generate_series、unnest 等),不转。FROM 里除了这一个调用还连了别的表(逗号、JOIN)的也不转:那是普通查询。
"""
from __future__ import annotations

import re
from typing import Optional

from common import sysobjects

_IDENT = r'(?:[A-Za-z_][\w$#]*|"[^"]+")'
_QUAL = r"(%s(?:\s*\.\s*%s){1,2})" % (_IDENT, _IDENT)
_CALL = re.compile(r"^\s*(?:call|exec|execute)\s+%s\s*\(" % _QUAL, re.I)
_SELECT_FN = re.compile(r"^\s*select\s+%s\s*\(" % _QUAL, re.I)
_FROM_FN = re.compile(r"^\s*select\b.*?\bfrom\s+%s\s*\(" % _QUAL, re.I | re.S)
# 调用后面可以跟的:别名、WHERE / GROUP / ORDER / LIMIT / 结尾;不能跟逗号或 JOIN(那是普通查询)
_TAIL_OK = re.compile(r"^\s*(?:(?:as\s+)?%s(?:\s*\([^)]*\))?)?\s*(?:(?:where|group|order|limit|offset|having|fetch)\b.*)?;?\s*$"
                      % _IDENT, re.I | re.S)
_TAIL_FROM_DUAL = re.compile(r"^\s*(?:(?:as\s+)?%s)?\s*(?:from\s+(?:sys\.)?dual)?\s*;?\s*$" % _IDENT, re.I)


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql)


def _after_parens(sql: str, open_at: int) -> Optional[str]:
    """从左括号起找配对的右括号(跳过引号里的内容),返回右括号之后的部分;不配对返回 None。"""
    depth, i, n = 0, open_at, len(sql)
    while i < n:
        c = sql[i]
        if c in "'\"":
            j = sql.find(c, i + 1)
            if j < 0:
                return None
            i = j
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return sql[i + 1:]
        i += 1
    return None


def _name(raw: str) -> str:
    return re.sub(r"\s+", "", raw)


def called_procedure(sql: str) -> Optional[str]:
    """SQL 只是在调用一个用户的过程 / 函数时,返回它的限定名(原样,如 pkg.proc 或 schema.pkg.proc);否则 None。"""
    text = _strip_comments(sql or "")
    for rx, tail_ok in ((_CALL, None), (_SELECT_FN, _TAIL_FROM_DUAL), (_FROM_FN, _TAIL_OK)):
        m = rx.match(text)
        if not m:
            continue
        name = _name(m.group(1))
        if sysobjects.is_system_schema(name.split(".")[0].strip('"')):
            return None
        rest = _after_parens(text, m.end() - 1)
        if rest is None:
            return None
        if tail_ok is not None and not tail_ok.match(rest):
            return None
        return name
    return None
