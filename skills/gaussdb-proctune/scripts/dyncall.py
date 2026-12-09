"""动态执行的 SQL 由入参决定时,请用户提供(2026-11-30 口径:缺信息就反问用户,不停在「要先定位」)。

`EXECUTE [IMMEDIATE] <表达式>`、`DBE_SQL.SQL_SET_SQL(ctx, <表达式>)`:执行什么要到运行时才知道,源码里看不出来。
慢在被动态调用的那个过程 / 语句里时(2026-11-28 现场:调度过程自身 289ms,总耗时 275 万 ms 全在动态 call 的接口过程里),
调优必须先知道是哪一个。这里找出拼进动态 SQL 的入参,以及源码里这些入参比较过的字面取值(候选),
报告「## 需要用户提供的信息」一节,模型据此反问用户。

只做静态文本分析:顺着 `变量 := 表达式;` 往回追两层;表达式是纯字符串常量(执行什么是固定的)的不算。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Iterable, List, Sequence, Set, Tuple

_IDENT = re.compile(r"[A-Za-z_][\w$#]*")
_STRING = re.compile(r"'(?:[^']|'')*'")
_EXEC = re.compile(r"(?is)\bexecute\s+(?:immediate\s+)?(.+?)(?=\busing\b|\binto\b|;)")
_DBE = re.compile(r"(?is)\bdbe_sql\s*\.\s*sql_set_sql\s*\(\s*[^,()]+,\s*(.+?)\)\s*;")
_MAX_CANDIDATES = 10
# 关键字与常见内置函数:不当成变量名
_NOT_VARS = {"select", "from", "where", "and", "or", "not", "null", "call", "begin", "end", "into", "using",
             "immediate", "execute", "upper", "lower", "trim", "concat", "nvl", "coalesce", "to_char", "quote_ident",
             "quote_literal", "format", "replace", "substr", "chr", "true", "false", "is", "in", "as"}


@dataclass(frozen=True)
class DynamicSite:
    line: int
    how: str                  # EXECUTE | DBE_SQL
    params: Tuple[str, ...]   # 拼进动态 SQL 的入参
    candidates: Tuple[str, ...]


def _line_of(body: str, idx: int) -> int:
    return body.count("\n", 0, idx) + 1


def _idents(expr: str) -> Set[str]:
    return {m.group(0).lower() for m in _IDENT.finditer(_STRING.sub(" ", expr))} - _NOT_VARS


def _assigned(body: str, var: str) -> List[str]:
    return [m.group(1) for m in re.finditer(r"(?is)\b%s\s*:=\s*(.+?);" % re.escape(var), body)]


def _sources(body: str, expr: str, depth: int = 2) -> Set[str]:
    """表达式里出现的名字,加上它们被赋过的值里的名字(往回追 depth 层)。"""
    names, frontier = set(), _idents(expr)
    for _ in range(depth + 1):
        names |= frontier
        nxt: Set[str] = set()
        for var in frontier:
            for value in _assigned(body, var):
                nxt |= _idents(value)
        frontier = nxt - names
    return names


def _candidates(body: str, params: Iterable[str]) -> Tuple[str, ...]:
    out: List[str] = []
    for p in params:
        pat = re.escape(p)
        for rx in (r"(?i)\b%s\s*(?:=|<>|!=)\s*('(?:[^']|'')*')" % pat, r"(?i)('(?:[^']|'')*')\s*=\s*%s\b" % pat):
            out += [m.group(1) for m in re.finditer(rx, body)]
        for m in re.finditer(r"(?i)\b%s\s+in\s*\(([^)]*)\)" % pat, body):
            out += _STRING.findall(m.group(1))
    seen, uniq = set(), []
    for v in out:
        if v not in seen:
            seen.add(v)
            uniq.append(v)
    return tuple(uniq[:_MAX_CANDIDATES])


def sites(body: str, args: Sequence) -> Tuple[DynamicSite, ...]:
    """执行内容由入参决定的动态 SQL。args:过程形参(有 .name 的对象)。"""
    params = {a.name.lower(): a.name for a in args if getattr(a, "name", "")}
    found: List[DynamicSite] = []
    for how, rx in (("EXECUTE", _EXEC), ("DBE_SQL", _DBE)):
        for m in rx.finditer(body or ""):
            expr = m.group(1).strip()
            if not _idents(expr):
                continue                     # 纯字符串常量:执行什么是固定的
            used = tuple(sorted(params[n] for n in _sources(body, expr) if n in params))
            found.append(DynamicSite(line=_line_of(body, m.start()), how=how, params=used,
                                     candidates=_candidates(body, used)))
    return tuple(sorted(found, key=lambda s: s.line))


def ask_section(found: Sequence[DynamicSite]) -> str:
    """「## 需要用户提供的信息」一节;没有由入参决定的动态 SQL 时为空串。"""
    if not found:
        return ""
    asked = sorted({p for s in found for p in s.params})
    question = ("请问 %s 平时传哪些值、哪一个最慢？" % "、".join("`%s`" % p for p in asked)
                if asked else "慢的那次实际执行了哪个过程或语句？")
    lines = ["\n## 需要用户提供的信息\n", question,
             "这里执行的是动态 SQL，源码能说明目标的选择方式，实际执行哪条要看调用记录。"]
    for s in found:
        who = ("由入参 " + "、".join("`%s`" % p for p in s.params) + " 决定") if s.params else "由过程里拼出来的变量决定"
        cand = (";源码里出现过的取值:" + "、".join(s.candidates)) if s.candidates else ""
        lines.append("- 第 %d 行(%s):%s%s" % (s.line, s.how, who, cand))
    lines.append("确认后只分析慢调用实际执行的语句或过程。")
    return "\n".join(lines) + "\n"
