"""索引扫描的三个数分开算：要扫多少索引项、回表取多少行、最后输出多少行。

btcostestimate / cost_index 的口径（PostgreSQL 9.2 的 selfuncs.c、costsize.c；
边界条件的取法与 rint(选择率 × 表行数) 已对 openGauss selfuncs.cpp 的 btcostestimate）：

  - **要扫的索引项** = 「边界条件」的选择率 × 表行数。边界条件：按索引列顺序，打头若干列上的
    等值条件，再加第一个不是等值的那一列上的条件（通常是范围），到此为止。后面列上的条件也写在
    Index Cond 里，但只在扫到的索引项上逐条判断，不缩小扫描范围。
  - **回表行数** = 全部索引条件的选择率 × 表行数。
  - **输出行数** = 回表行数再乘 Filter 的选择率，就是计划里的 Plan Rows。

只有「没有 Filter、Index Cond 全是边界条件」时三个数相等，才能拿 Plan Rows 反推（resolve 原来的
做法，这种计划照旧）。日期打头的 (日期列, 账号列) 索引上查「近几天 + 某账号」：要扫的是那几天
的全部索引项（上千万），回表、输出只有几行 —— 拿输出行数反推，索引侧会少算 7 个数量级。

这种计划的选择率只能按统计信息估。估不了（条件带参数、文本列比大小、常量落在直方图两端……）
就抛 ModelError，校准闸判「未建模」并写明原因，而不是报一个让人以为数据有问题的超差。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

import costmodel
import selectivity
from costmodel import ModelError

RANGE_OPS = ("<", "<=", ">", ">=")
_BOUNDARY_EQ_OPS = ("=", "isnull", "saop")    # btcostestimate 里算「这一列是等值」的
_CMP_RE = re.compile(r">=|<=|<>|!=|=|<|>")
_AND_RE = re.compile(r"\s+AND\s+", re.I)
_IS_NULL_RE = re.compile(r"^(.*?)\s+IS\s+(NOT\s+)?NULL$", re.I | re.S)
_COLUMN_RE = re.compile(r'^(?:"?[A-Za-z_][A-Za-z0-9_$]*"?\.)?"?([A-Za-z_][A-Za-z0-9_$]*)"?$')
_PARAM_RE = re.compile(r"^\$\d+$")
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
# date 与 timestamp 同一个插值刻度(selfuncs.cpp convert_timevalue_to_scalar:date 经 date2timestamp_no_overflow
# 换成微秒)。A 兼容库建表写的 date 实为 timestamp(0)(gram.y ConstDatetime),B / PG 兼容是真 date,两者都按时间算。
# smalldatetime 不在内:convert_to_scalar 不认它,规划器桶内一律按 0.5,线性插值对不上,判未建模。
_TIME_TYPE_RE = re.compile(r"^(timestamp|date)\b")
_NUMBER_TYPE_RE = re.compile(
    r"^(smallint|integer|bigint|int[248]?|numeric|decimal|real|double precision|float[48]?|number)\b")
# 输出行数交叉核对的容差：两边都按 clamp_row_est 取整，口径一致时应当逐行相等
_ROWS_TOLERANCE = 0.01


@dataclass(frozen=True)
class Clause:
    """Index Cond / Filter 里最外层 AND 拆出来的一个条件。解析不出的部分留空，由用到它的地方拒绝。"""
    text: str
    column: str = ""            # 小写列名
    op: str = "other"           # = < <= > >= / isnull / saop（= ANY）/ other
    rhs_kind: str = "other"     # const / param / column / other
    value: str = ""             # 常量的字面值（去掉引号）
    cast: str = ""              # 右边最外层的类型转换（小写），判比较口径用


@dataclass(frozen=True)
class Split:
    index_quals: Tuple[Clause, ...]
    boundary: Tuple[Clause, ...]
    filters: Tuple[Clause, ...]

    @property
    def has_filter(self) -> bool:
        return bool(self.filters)

    @property
    def back_derivable(self) -> bool:
        """三个数相等，可以拿 Plan Rows 反推。单个索引条件时边界就是它自己（解析不出列也一样）。"""
        if self.has_filter:
            return False
        return len(self.index_quals) <= 1 or len(self.boundary) == len(self.index_quals)


@dataclass(frozen=True)
class Selectivities:
    boundary: float             # 边界条件 → 要扫的索引项
    heap: float                 # 全部索引条件 → 回表行数
    notes: Tuple[str, ...]


StatsOf = Callable[[str], selectivity.ColumnStats]


# --- 解析 --------------------------------------------------------------------

def split(index_cond: str, filter_text: str, index_columns: Sequence[str]) -> Split:
    quals = parse_conjuncts(index_cond)
    return Split(quals, boundary_quals(quals, index_columns), parse_conjuncts(filter_text))


def parse_conjuncts(text: str) -> Tuple[Clause, ...]:
    return tuple(parse_clause(part) for part in _split_and(text or ""))


def parse_clause(text: str) -> Clause:
    body = _strip_parens(text)
    null_test = _IS_NULL_RE.match(body)
    if null_test:
        return Clause(text, _column_of(null_test.group(1)), "other" if null_test.group(2) else "isnull")
    found = _top_operator(body)
    if found is None:
        return Clause(text)
    start, op = found
    column = _column_of(body[:start])
    rhs = body[start + len(op):].strip()
    if re.match(r"^(ANY|ALL)\s*\(", rhs, re.I):
        return Clause(text, column, "saop" if op == "=" and rhs[:3].upper() == "ANY" else "other")
    if op in ("<>", "!="):
        return Clause(text, column, "other")
    kind, value, cast = _rhs_of(rhs)
    return Clause(text, column, op, kind, value, cast)


def boundary_quals(clauses: Sequence[Clause], index_columns: Sequence[str]) -> Tuple[Clause, ...]:
    """btcostestimate 的 indexBoundQuals：等值前缀，加第一个不是等值的那一列，到此为止。"""
    out: List[Clause] = []
    for column in index_columns:
        here = [c for c in clauses if c.column == column]
        if not here:
            break
        out.extend(here)
        if not any(c.op in _BOUNDARY_EQ_OPS for c in here):
            break
    return tuple(out)


def compare_kind(cast: str) -> str:
    if _TIME_TYPE_RE.match(cast or ""):
        return selectivity.TIME_KIND
    if _NUMBER_TYPE_RE.match(cast or ""):
        return selectivity.NUMBER_KIND
    return "text"


# --- 估算 --------------------------------------------------------------------

def estimate(sp: Split, stats_of: StatsOf, ntuples: float, plan_rows: float,
             index_columns: Sequence[str]) -> Selectivities:
    """按统计信息估边界条件与全部索引条件的选择率。估不了就抛 ModelError（判未建模）。"""
    stray = [c.text for c in sp.index_quals if c.column not in index_columns]
    if stray:
        raise ModelError(_why(sp, "Index Cond 里的 %s 对不上索引列 (%s)"
                              % ("、".join(stray), ", ".join(index_columns))))
    try:
        boundary = clause_selectivity(sp.boundary, stats_of, ntuples)
        heap = (clause_selectivity(sp.index_quals, stats_of, ntuples) if sp.has_filter
                else min(1.0, max(0.0, plan_rows / ntuples)))
    except selectivity.SelectivityError as exc:
        raise ModelError(_why(sp, _sentence(exc))) from exc
    notes = (_three_numbers(sp, boundary, heap, ntuples, plan_rows),
             _cross_check(sp, stats_of, ntuples, heap, plan_rows))
    return Selectivities(boundary=boundary, heap=heap, notes=notes)


def clause_selectivity(clauses: Sequence[Clause], stats_of: StatsOf, ntuples: float) -> float:
    """clauselist_selectivity 的口径：同一列的上下界合成区间，不同列按独立相乘。"""
    unnamed = [c.text for c in clauses if not c.column]
    if unnamed:
        raise selectivity.SelectivityError("条件 %s 解析不出列名" % "、".join(unnamed))
    sel = 1.0
    for column in dict.fromkeys(c.column for c in clauses):
        here = [c for c in clauses if c.column == column]
        sel *= _column_selectivity(here, stats_of(column), ntuples)
    return sel


def _column_selectivity(clauses: Sequence[Clause], stat, ntuples: float) -> float:
    lower = [c for c in clauses if c.op in (">", ">=")]
    upper = [c for c in clauses if c.op in ("<", "<=")]
    if len(lower) > 1 or len(upper) > 1:
        raise selectivity.SelectivityError(
            "同一列上有多个同向的范围条件（%s），不估" % "、".join(c.text for c in clauses))
    sel = 1.0
    for clause in clauses:
        if clause.op not in RANGE_OPS:
            sel *= _eq_selectivity(clause, stat, ntuples)
    lo = _range_selectivity(lower[0], stat) if lower else None
    hi = _range_selectivity(upper[0], stat) if upper else None
    if lo is not None and hi is not None:
        return sel * selectivity.range_pair(lo, hi)
    return sel * (lo if lo is not None else hi if hi is not None else 1.0)


def _eq_selectivity(clause: Clause, stat, ntuples: float) -> float:
    if clause.op != "=":
        raise selectivity.SelectivityError("条件 %s 的选择率这里不估（只估等值和范围）" % clause.text)
    if clause.rhs_kind == "const":
        return selectivity.eq_const(stat, ntuples, clause.value)
    if clause.rhs_kind == "param":
        return selectivity.eq_param(stat, ntuples)
    raise selectivity.SelectivityError("条件 %s 的右边是列或表达式（连接条件），单表统计估不了" % clause.text)


def _range_selectivity(clause: Clause, stat) -> float:
    if clause.rhs_kind == "param":
        raise selectivity.SelectivityError(
            "范围条件 %s 的边界是参数，值不知道（规划器这时按默认选择率估）" % clause.text)
    if clause.rhs_kind != "const":
        raise selectivity.SelectivityError("范围条件 %s 的边界不是常量" % clause.text)
    kind = compare_kind(clause.cast)
    if selectivity.endpoint_sensitive(stat, clause.op, clause.value, kind):
        raise selectivity.SelectivityError(
            "范围条件 %s 的常量落在直方图第一桶、最后一桶或直方图之外 —— 规划器这时会去索引里取"
            "实际最小 / 最大值替换直方图端点（get_actual_variable_range），SQL 里拿不到，不猜"
            % clause.text)
    return selectivity.ineq_const(stat, clause.op, clause.value, kind)


def _why(sp: Split, cause: str) -> str:
    shape = []
    if len(sp.boundary) < len(sp.index_quals):
        shape.append("Index Cond 里有不缩小扫描范围的后续列条件")
    if sp.has_filter:
        shape.append("带 Filter")
    return ("这类计划（%s）要扫的索引项数只取决于打头列的边界条件（等值前缀加第一个范围列），"
            "回表行数取决于全部索引条件，都不能从最终输出行数反推；按统计信息直接估又估不了：%s。"
            "所以判未建模 —— 不是数据有问题。" % ("、".join(shape) or "条件解析不全", cause))


def _three_numbers(sp: Split, boundary: float, heap: float, ntuples: float,
                   plan_rows: float) -> str:
    heap_source = ("全部索引条件的选择率按统计信息估 —— 有 Filter，计划行数是过滤之后的"
                   if sp.has_filter else "没有 Filter，回表的行就是输出的行，取计划行数")
    return ("三个数分开算：要扫的索引项约 %.0f 个（打头列边界条件 %s 的选择率 %.6g，按统计信息估）；"
            "回表 %.0f 行（%s）；输出 %.0f 行（计划）。"
            % (max(1.0, round(boundary * ntuples)), " AND ".join(c.text for c in sp.boundary) or "无",
               boundary, costmodel.clamp_row_est(heap * ntuples), heap_source, plan_rows))


def _cross_check(sp: Split, stats_of: StatsOf, ntuples: float, heap: float,
                 plan_rows: float) -> str:
    """按统计信息估一遍输出行数，与计划行数对照：对不上说明选择率估得跟规划器不一样。

    那时复算对不上也说明不了代价公式的问题，所以判未建模；核对不了（Filter 估不了）就如实写明。
    """
    try:
        index_sel = heap if sp.has_filter else clause_selectivity(sp.index_quals, stats_of, ntuples)
        filter_sel = clause_selectivity(sp.filters, stats_of, ntuples)
    except selectivity.SelectivityError as exc:
        return "输出行数没能交叉核对（%s）。" % _sentence(exc)
    rows = costmodel.clamp_row_est(index_sel * filter_sel * ntuples)
    if abs(rows - plan_rows) > max(1.0, _ROWS_TOLERANCE * plan_rows):
        raise ModelError(
            "按统计信息估的输出行数 %.0f 与计划的 %.0f 行对不上 —— 选择率估得跟规划器不一样，"
            "这时复算对不上也说明不了代价公式的问题，判未建模。" % (rows, plan_rows))
    return "输出行数交叉核对：按统计信息估 %.0f 行，与计划的 %.0f 行一致。" % (rows, plan_rows)


# --- 文本处理 ----------------------------------------------------------------

def _sentence(exc: Exception) -> str:
    """异常文字嵌进别的句子里时去掉句末的句号，免得出现「不猜。）。」。"""
    return str(exc).rstrip("。. ")


def _top_mask(text: str) -> List[bool]:
    """每个字符是否在最外层（不在引号里、不在括号里）。'' 转义会先关后开，结果一样。"""
    mask, depth, quote = [], 0, False
    for ch in text:
        if quote:
            quote = ch != "'"
            mask.append(False)
            continue
        if ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        mask.append(depth == 0 and ch not in "'()")
    return mask


def _closing(text: str, start: int) -> int:
    depth, quote = 0, False
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            quote = ch != "'"
        elif ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _strip_parens(text: str) -> str:
    body = (text or "").strip()
    while body.startswith("(") and _closing(body, 0) == len(body) - 1:
        body = body[1:-1].strip()
    return body


def _split_and(text: str) -> List[str]:
    body = _strip_parens(text)
    if not body:
        return []
    mask, parts, start = _top_mask(body), [], 0
    for match in _AND_RE.finditer(body):
        if all(mask[match.start():match.end()]):
            parts.append(body[start:match.start()])
            start = match.end()
    parts.append(body[start:])
    return [p.strip() for p in parts if p.strip()]


def _top_operator(body: str) -> Optional[Tuple[int, str]]:
    mask = _top_mask(body)
    for match in _CMP_RE.finditer(body):
        if mask[match.start()]:
            return match.start(), match.group(0)
    return None


def _peel(text: str) -> Tuple[str, str]:
    """去掉外层括号和类型转换，返回 (本体, 最外层那个转换的类型)。"""
    body, cast = (text or "").strip(), ""
    while True:
        body = _strip_parens(body)
        mask = _top_mask(body)
        cut = max((i for i in range(len(body) - 1)
                   if body[i:i + 2] == "::" and mask[i]), default=-1)
        if cut < 0:
            return body, cast
        cast = cast or body[cut + 2:].strip().lower()
        body = body[:cut]


def _column_of(text: str) -> str:
    match = _COLUMN_RE.match(_peel(text)[0])
    return match.group(1).lower() if match else ""


def _rhs_of(text: str) -> Tuple[str, str, str]:
    body, cast = _peel(text)
    if len(body) >= 2 and body[0] == "'" and body[-1] == "'" and "'" not in body[1:-1].replace("''", ""):
        return "const", body[1:-1].replace("''", "'"), cast
    if _NUMBER_RE.match(body):
        return "const", body, cast or "numeric"
    if _PARAM_RE.match(body):
        return "param", "", cast
    if _COLUMN_RE.match(body):
        return "column", "", cast
    return "other", "", cast
