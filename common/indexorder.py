"""索引列序与条件不配:Index Cond 里前面的列走范围、后面的列走等值(gaussdb-sqltune / gaussdb-explain 共用,1.6.2)。

**为什么要单列一条。** 复合索引 (a, b) 上写 `a >= … AND b = …`,B-tree 只能用 a 的范围定扫描边界,b 的等值
只能在扫过的索引项里逐条过滤:范围内的索引项全扫一遍,最后只留下几行。计划看着「走了索引」,通用规则一条都不报,
读报告的人也不会想到是列序不对。等值列在前的 (b, a) 才能让两个条件一起定边界。

**怎么认。** Index Cond 按最外层 AND 拆开,每个条件认出「列 运算符 …」:= / = ANY 算等值,< <= > >= 算范围,
左边的列可带括号与类型转换(Index Cond 里的转换都是索引用得上的),
列上套函数的不认。按索引列的顺序走:知道索引定义就按定义里的列序;不知道(只拿到计划文本)
就按 Index Cond 里条件出现的顺序 —— 计划里的索引条件是按索引列排好的。第一个「没有等值、只有范围」的列之后
还有等值列,就是列序不配。前导列根本没有条件的不报(那是另一回事)。

只给结构上的事实和建议的列序;线上建索引写 CREATE INDEX CONCURRENTLY,需人工执行。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

EQ, RANGE, OTHER = "eq", "range", "other"
KIND = "index_column_order"

_SCAN_RE = re.compile(r"\b(Index Only Scan|Index Scan|Bitmap Index Scan)(?: Backward)? using (\S+)(?: on (\S+))?")
_INDEX_COND_RE = re.compile(r"^\s*Index Cond:\s*(.*)$")
_NODE_RE = re.compile(r"^\s*->")
# 左边是列,可带别名、括号与类型转换:Index Cond 里出现的转换都是索引用得上的(如 varchar 列的 `(col)::text`)
_CLAUSE_RE = re.compile(r'^\(?(?:[A-Za-z_][\w$]*\.)?"?([A-Za-z_][\w$]*)"?\)?(?:::[A-Za-z_][\w ]*?(?:\(\d+(?:,\d+)?\))?)?'
                        r'\s*(=|<=|>=|<|>)\s*(.+)$', re.S)
_DEF_COLS_RE = re.compile(r"\bUSING \w+ \((.*)\)", re.I)


@dataclass(frozen=True)
class Qual:
    column: str             # 小写列名;认不出为空
    kind: str               # eq / range / other
    text: str


@dataclass(frozen=True)
class Misorder:
    range_column: str                # 走范围、因而截断了扫描边界的那一列
    eq_columns: Tuple[str, ...]      # 排在它后面、只能逐条过滤的等值列


def _strip_parens(text: str) -> str:
    body = text.strip()
    while body.startswith("(") and body.endswith(")") and _closing(body) == len(body) - 1:
        body = body[1:-1].strip()
    return body


def _closing(text: str) -> int:
    """text[0] 是 '(' 时,与它配对的 ')' 的下标(跳过字符串字面量);配不上返回 -1。"""
    depth, quoted = 0, False
    for i, ch in enumerate(text):
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def split_and(text: str) -> List[str]:
    """最外层 AND 拆开(括号、字符串字面量里的不拆)。"""
    body, parts, depth, quoted, start = _strip_parens(text or ""), [], 0, False, 0
    upper = body.upper()
    for i, ch in enumerate(body):
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch in "()":
            depth += 1 if ch == "(" else -1
        elif not quoted and depth == 0 and upper.startswith(" AND ", i):
            parts.append(body[start:i])
            start = i + 5
    parts.append(body[start:])
    return [p.strip() for p in parts if p.strip()]


def parse_qual(text: str) -> Qual:
    m = _CLAUSE_RE.match(_strip_parens(text))
    if not m:
        return Qual("", OTHER, text)
    op, rhs = m.group(2), m.group(3).lstrip()
    if op == "=":
        return Qual(m.group(1).lower(), EQ, text)
    return Qual(m.group(1).lower(), RANGE if not re.match(r"(ANY|ALL)\s*\(", rhs, re.I) else OTHER, text)


def parse_quals(index_cond: str) -> Tuple[Qual, ...]:
    return tuple(parse_qual(part) for part in split_and(index_cond))


def index_columns(definition: str) -> Tuple[str, ...]:
    """CREATE INDEX … USING btree (a, b DESC) → ("a", "b");表达式列记为空串(占住位置,不参与比对)。"""
    m = _DEF_COLS_RE.search(definition or "")
    if not m:
        return ()
    return tuple("" if part.startswith("(") else part.split()[0].strip('"').lower()
                 for part in _split_commas(m.group(1)))


def _split_commas(text: str) -> List[str]:
    """最外层逗号拆开(表达式列里的逗号不拆)。"""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in "()":
            depth += 1 if ch == "(" else -1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def misorder(quals: Sequence[Qual], columns: Sequence[str] = ()) -> Optional[Misorder]:
    """按索引列序(不给就按条件出现的顺序)找「范围列之后还有等值列」;没有返回 None。"""
    order = [c for c in columns if c] if columns else list(dict.fromkeys(q.column for q in quals if q.column))
    kinds = {}
    for q in quals:
        if q.column:
            kinds.setdefault(q.column, set()).add(q.kind)
    if not order or order[0] not in kinds:
        return None
    range_col, eqs = "", []
    for col in order:
        here = kinds.get(col)
        if not here:
            break
        if not range_col and EQ not in here:
            if RANGE not in here:
                return None
            range_col = col
        elif range_col and EQ in here:
            eqs.append(col)
    return Misorder(range_col, tuple(eqs)) if range_col and eqs else None


def scan_text_plan(plan_text: str) -> List[Tuple[str, str, str, Misorder]]:
    """只有计划文本时:[(索引名, 表名, Index Cond 原文, Misorder)],列序按条件出现的顺序。"""
    out, current = [], None
    for line in (plan_text or "").splitlines():
        scan = _SCAN_RE.search(line)
        if scan:
            current = (scan.group(2), (scan.group(3) or "").split(".")[-1])
            continue
        if _NODE_RE.match(line):
            current = None
        cond = _INDEX_COND_RE.match(line)
        if cond and current:
            found = misorder(parse_quals(cond.group(1)))
            if found:
                out.append((current[0], current[1], cond.group(1).strip(), found))
            current = None
    return out


def suggestion(table: str, found: Misorder, schema: str = "") -> str:
    """等值列在前、范围列在后的建议列序与 DDL(需人工执行)。"""
    cols = list(found.eq_columns) + [found.range_column]
    name = "idx_%s_%s" % (table, "_".join(cols))
    target = "%s.%s" % (schema, table) if schema else table
    return ("CREATE INDEX CONCURRENTLY %s ON %s (%s);" % (name[:63], target, ", ".join(cols)))


def summary(index: str, found: Misorder) -> str:
    return ("索引 %s 的列序与条件不配:%s 走范围,排在它后面的 %s 走等值 —— 扫描边界只由 %s 的范围定,"
            "范围内的索引项要全扫一遍,%s 只能在扫过的项里逐条过滤"
            % (index, found.range_column, "、".join(found.eq_columns), found.range_column,
               "、".join(found.eq_columns)))


def text_advice(table: str, found: Misorder) -> str:
    """只有计划文本(不知道索引目录)时的建议。"""
    return ("考虑等值列在前、范围列在后的复合索引:`%s`(线上用 CONCURRENTLY 不锁写,需 DBA 评估后人工执行)。"
            "建之前先用 gaussdb-sqltune 看这张表现有的索引,确认没有以 %s 打头的索引、近期也没有删过这样的索引。"
            % (suggestion(table, found), found.eq_columns[0]))
