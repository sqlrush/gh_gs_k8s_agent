"""条件:选择率估算(selfuncs.c 口径)与计划里的写法(openGauss 的 deparse,含隐式类型转换)。

选择率(有统计时):
  - 等值、取值已知(字面量):在高频值里就取它的频率;否则 (1 − 高频值频率和 − 空值比例) ÷ (不同值个数 − 高频值个数),
    且不超过最小的高频值频率(var_eq_const)。
  - 等值、取值未知(绑定参数 $n):(1 − 空值比例) ÷ 不同值个数,不超过最大的高频值频率(var_eq_non_const)。
  - 不等(<、<=、>、>=)字面量:按直方图插值,再加满足条件的高频值;取值未知按 1/3。同列上下界都有时
    合成区间(hi + lo − 1),都是参数时按 0.005(DEFAULT_RANGE_INEQ_SEL)。
  - LIKE 0.005、IS NULL 取空值比例、IN 按各元素等值之和、<> 取 1 − 等值。
  - 没有统计(表从未收集过):等值 0.005、不等 1/3、区间 0.005。
写法(EXPLAIN 文本里的样子):
  - varchar 列:((acct_no)::text = ($1)::text)、((acct_no)::text = '6222...'::text);char(n):(acct_status = 'N'::bpchar);
  - timestamp 列:(txn_time >= '2026-11-08 00:00:00'::timestamp without time zone);A 兼容库的 date 列是 timestamp(0)
    (txn_date >= '2026-11-08 00:00:00'::timestamp(0) without time zone)(待核实);整数列:(acct_id = 42);
  - 执行历史里的计划常量一律打码成 '***'(整数列不带类型:(id <= '***'),与录像一致)。
"""
from __future__ import annotations

import bisect
import datetime as _dt
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .sqlplan_colstats import ColStat
from .sqlplan_stats import base_type

DEFAULT_EQ_SEL = 0.005
DEFAULT_INEQ_SEL = 1.0 / 3.0
DEFAULT_RANGE_INEQ_SEL = 0.005
DEFAULT_MATCH_SEL = 0.005
MASK = "'***'"
_TEXTLIKE = ("varchar", "character varying", "nvarchar2", "varchar2")
_INT = ("bigint", "int8", "integer", "int4", "int", "smallint", "int2")
_TS_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d")


@dataclass(frozen=True)
class Qual:
    """绑定到某张表某一列上的一个条件。rhs 为原文($1、'abc'、42、o.cust_no);join 条件带对端别名与列。"""
    alias: str
    column: str
    op: str
    rhs: str
    rhs_alias: str = ""
    rhs_column: str = ""
    custom: bool = False     # 绑定参数按「执行时已知、但不在高频值里的取值」估(custom plan);EXPLAIN 里的 $n 不设
    in_consts: bool = False  # 扩展 in_list_const_sel:IN (常量, …) 按各常量的等值选择率相加(scalararraysel)
    func: bool = False       # 扩展 plan_cond_funcs:右侧是函数调用(易变函数,规划时不知道取值,逐行调用)

    @property
    def is_join(self) -> bool:
        return bool(self.rhs_column)

    @property
    def is_param(self) -> bool:
        return self.rhs.startswith("$") or self.rhs in ("?", "(")

    @property
    def is_const(self) -> bool:
        return not self.is_join and not self.is_param


# ---------------------------------------------------------------- 值的比较(直方图插值用)

def literal_text(rhs: str) -> str:
    return rhs[1:-1].replace("''", "'") if len(rhs) >= 2 and rhs[0] == "'" and rhs[-1] == "'" else rhs


def parse_ts(text: str) -> Optional[_dt.datetime]:
    for fmt in _TS_FORMATS:
        try:
            return _dt.datetime.strptime(text.strip()[:26], fmt)
        except ValueError:
            continue
    return None


def scalar(value: str, typ: str) -> Optional[float]:
    base = base_type(typ)
    if base in ("timestamp", "timestamptz", "date"):
        ts = parse_ts(value)
        return ts.timestamp() if ts else None
    try:
        return float(value)
    except ValueError:
        return None


def _hist_fraction(hist: Sequence[str], value: str, typ: str) -> float:
    """直方图里小于 value 的比例(ineq_histogram_selectivity 的线性插值)。"""
    n = len(hist)
    if n < 2:
        return 0.5
    num = scalar(value, typ)
    keys = [scalar(h, typ) for h in hist]
    if num is not None and all(k is not None for k in keys):
        if num <= keys[0]:
            return 0.0
        if num >= keys[-1]:
            return 1.0
        i = bisect.bisect_right(keys, num) - 1
        span = keys[i + 1] - keys[i]
        frac = (num - keys[i]) / span if span > 0 else 0.5
        return (i + frac) / (n - 1)
    i = bisect.bisect_right(list(hist), value) - 1
    if i < 0:
        return 0.0
    if i >= n - 1:
        return 1.0
    return (i + 0.5) / (n - 1)


def _mcv_matching(stat: ColStat, value: str, typ: str, op: str) -> float:
    total = 0.0
    for v, f in zip(stat.mcv, stat.mcf):
        a, b = scalar(v, typ), scalar(value, typ)
        lhs, rhs = (a, b) if a is not None and b is not None else (v, value)
        if (op == "<" and lhs < rhs) or (op == "<=" and lhs <= rhs) or (op == ">" and lhs > rhs) or \
                (op == ">=" and lhs >= rhs):
            total += f
    return total


# ---------------------------------------------------------------- 选择率

def eq_sel(stat: Optional[ColStat], rows: float, q: Qual) -> float:
    if stat is None:
        return DEFAULT_EQ_SEL
    if stat.n_distinct == -1.0:
        return 1.0 / max(rows, 1.0)
    nd = stat.distinct(rows)
    if not q.func and (q.is_const or q.custom):
        val = literal_text(q.rhs)
        if val in stat.mcv:
            return stat.mcf[stat.mcv.index(val)]
        sel = 1.0 - sum(stat.mcf) - stat.null_frac
        other = nd - len(stat.mcv)
        sel = sel / other if other > 1 else sel
        return min(sel, stat.mcf[-1]) if stat.mcf else sel
    sel = (1.0 - stat.null_frac) / nd if nd > 1 else 1.0 - stat.null_frac
    return min(sel, stat.mcf[0]) if stat.mcf else sel


def ineq_sel(stat: Optional[ColStat], typ: str, q: Qual) -> float:
    """单边不等:返回满足条件的比例。"""
    if stat is None or not q.is_const or q.func:
        return DEFAULT_INEQ_SEL
    val = literal_text(q.rhs)
    hist_part = 1.0 - stat.null_frac - sum(stat.mcf)
    below = _hist_fraction(stat.histogram, val, typ) if stat.histogram else 0.5
    frac = below if q.op in ("<", "<=") else 1.0 - below
    return max(0.0, min(1.0, hist_part * frac + _mcv_matching(stat, val, typ, q.op)))


def qual_sel(stat: Optional[ColStat], typ: str, rows: float, q: Qual) -> float:
    if q.op == "=":
        return eq_sel(stat, rows, q)
    if q.op == "<>":
        return 1.0 - eq_sel(stat, rows, q)
    if q.op in ("<", "<=", ">", ">="):
        return ineq_sel(stat, typ, q)
    if q.op == "isnull":
        return stat.null_frac if stat else DEFAULT_EQ_SEL
    if q.op == "in":
        consts = _in_consts(q) if q.in_consts else ()
        if consts:
            return min(1.0, sum(eq_sel(stat, rows, Qual(q.alias, q.column, "=", c)) for c in consts))
        n = max(1, q.rhs.count(",") + 1) if q.rhs.startswith("(") else 1
        return min(1.0, n * eq_sel(stat, rows, Qual(q.alias, q.column, "=", "$1")))
    return DEFAULT_MATCH_SEL


def _in_consts(q: Qual) -> Tuple[str, ...]:
    """IN 列表里的元素都是常量时返回它们(去掉引号的写法交给 eq_sel 的 literal_text);有参数或认不出时返回空。"""
    if not q.rhs.startswith("("):
        return ()
    items = tuple(x.strip() for x in q.rhs.strip().strip("()").split(",") if x.strip())
    if not items or any(x.startswith("$") or x == "?" for x in items):
        return ()
    return items


def clause_sel(stats: Dict[str, Optional[ColStat]], types: Dict[str, str], rows: float, quals: Sequence[Qual]) -> float:
    """clauselist_selectivity:同列上下界合成区间,其余相乘(假设独立)。"""
    sel, used = 1.0, set()
    for i, q in enumerate(quals):
        if i in used or q.is_join:
            continue
        pair = _range_partner(quals, i, used)
        if pair is not None:
            used.update({i, pair})
            sel *= _range_sel(stats.get(q.column), types.get(q.column, ""), q, quals[pair])
            continue
        sel *= qual_sel(stats.get(q.column), types.get(q.column, ""), rows, q)
    return max(sel, 0.0)


def _range_partner(quals: Sequence[Qual], i: int, used) -> Optional[int]:
    q = quals[i]
    if q.op not in ("<", "<=", ">", ">="):
        return None
    want = ("<", "<=") if q.op in (">", ">=") else (">", ">=")
    for j in range(i + 1, len(quals)):
        o = quals[j]
        if j not in used and not o.is_join and o.column == q.column and o.alias == q.alias and o.op in want:
            return j
    return None


def _range_sel(stat: Optional[ColStat], typ: str, a: Qual, b: Qual) -> float:
    if stat is None or (not a.is_const and not b.is_const):
        return DEFAULT_RANGE_INEQ_SEL
    s = ineq_sel(stat, typ, a) + ineq_sel(stat, typ, b) - 1.0
    if s <= 0:
        return 1e-10 if s > -0.01 else DEFAULT_RANGE_INEQ_SEL
    return s


# ---------------------------------------------------------------- 写法

def _ts_literal(value: str) -> str:
    ts = parse_ts(value)
    return ts.strftime("%Y-%m-%d %H:%M:%S") if ts else value


def _const(typ: str, rhs: str, masked: bool) -> str:
    base = base_type(typ)
    is_str = rhs.startswith("'")
    if masked:
        if base in _INT:
            return MASK
        rhs, is_str = MASK, True
    if base in _TEXTLIKE or base == "text":
        return "%s::text" % (rhs if is_str else "'%s'" % rhs)
    if base in ("char", "character", "bpchar"):
        return "%s::bpchar" % (rhs if is_str else "'%s'" % rhs)
    if base == "timestamp":
        return "'%s'::timestamp without time zone" % _ts_literal(literal_text(rhs)) if not masked else \
            "%s::timestamp without time zone" % MASK
    if base == "date":
        return "'%s'::timestamp(0) without time zone" % _ts_literal(literal_text(rhs)) if not masked else \
            "%s::timestamp(0) without time zone" % MASK
    if base == "timestamptz":
        return "%s::timestamp with time zone" % (rhs if is_str else "'%s'" % rhs)
    if base == "numeric":
        return ("%s::numeric" % rhs) if (is_str or masked) else "%s::numeric" % rhs
    return rhs


def _lhs(col: str, typ: str, prefix: str) -> str:
    ref = prefix + col
    return "(%s)::text" % ref if base_type(typ) in _TEXTLIKE else ref


def _rhs(q: Qual, typ: str, rhs_typ: str, masked: bool) -> str:
    if q.func:
        return func_text(q.rhs, typ, masked)
    if q.is_join:
        ref = "%s.%s" % (q.rhs_alias, q.rhs_column) if q.rhs_alias else q.rhs_column
        return "(%s)::text" % ref if base_type(rhs_typ or typ) in _TEXTLIKE else ref
    if q.is_param and not masked:
        return "(%s)::text" % q.rhs if base_type(typ) in _TEXTLIKE else q.rhs
    return _const(typ, q.rhs, masked)


# ---------------------------------------------------------------- 扩展 plan_cond_funcs:条件右侧是函数调用

FUNC_RHS = re.compile(r"^\s*([A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)?)\s*\((.*)\)\s*$", re.S)
FUNC_PROCOST = 100.0         # PL 函数的 procost 默认 100:每调用一次按 100 个 cpu_operator_cost 计


def is_func_rhs(rhs: str) -> bool:
    return bool(FUNC_RHS.match(rhs or ""))


def _func_args(body: str) -> List[str]:
    """按顶层逗号切参数(引号里的逗号不切)。"""
    out, cur, quoted = [], [], False
    for ch in body:
        if ch == "'":
            quoted = not quoted
        if ch == "," and not quoted:
            out.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    return out + [tail] if tail or out else out


def _func_arg(arg: str, masked: bool) -> str:
    if arg.startswith("'"):
        return "%s::character varying" % (MASK if masked else arg)
    if masked and not arg.startswith("$"):
        return MASK
    return MASK if masked else arg


def func_text(rhs: str, typ: str, masked: bool = False) -> str:
    """函数调用在计划里的写法:字符串实参带 ::character varying,varchar 列比较时整个调用转成 text(待核实)。"""
    m = FUNC_RHS.match(rhs)
    if not m:
        return rhs
    call = "%s(%s)" % (m.group(1), ", ".join(_func_arg(a, masked) for a in _func_args(m.group(2))))
    return "(%s)::text" % call if base_type(typ) in _TEXTLIKE else call


def qual_ops(quals: Sequence[Qual]):
    """一行上算这些条件的 cpu_operator_cost 个数:每个条件 1 个,右侧是函数调用的再加 procost。
    没有函数条件时原样返回 len(quals)(整数,代价算式与原来逐位相同)。"""
    n_func = sum(1 for q in quals if q.func)
    return len(quals) if not n_func else len(quals) + n_func * FUNC_PROCOST


_OPNAME = {"like": "~~", "=": "=", "<>": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}


def deparse(q: Qual, typ: str, prefix: str = "", masked: bool = False, rhs_typ: str = "") -> str:
    """一个条件在计划里的写法(带外层括号)。prefix 为列前缀(如 "o."),本表扫描条件里不带。"""
    if q.op == "isnull":
        return "(%s%s IS NULL)" % (prefix, q.column)
    if q.op == "in":
        return _in_text(q, typ, prefix, masked)
    return "(%s %s %s)" % (_lhs(q.column, typ, prefix), _OPNAME.get(q.op, q.op), _rhs(q, typ, rhs_typ, masked))


def _in_text(q: Qual, typ: str, prefix: str, masked: bool) -> str:
    items = [x.strip() for x in q.rhs.strip("()").split(",") if x.strip()]
    lhs = _lhs(q.column, typ, prefix)
    if masked:
        return "(%s = ANY (%s))" % (lhs, MASK + _array_type(typ))
    if items and all(x.startswith("$") for x in items):
        return "(%s = ANY (ARRAY[%s]))" % (lhs, ", ".join(items))
    vals = ",".join(literal_text(x) for x in items)
    return "(%s = ANY ('{%s}'%s))" % (lhs, vals, _array_type(typ))


def _array_type(typ: str) -> str:
    base = base_type(typ)
    if base in _TEXTLIKE or base == "text":
        return "::text[]"
    if base in ("bigint", "int8"):
        return "::bigint[]"
    if base in _INT:
        return "::integer[]"
    if base == "numeric":
        return "::numeric[]"
    return "::text[]"


def joined(parts: Sequence[str]) -> str:
    """多个条件用 AND 连起来:一个时原样,多个时外面再包一层括号。"""
    items = [p for p in parts if p]
    if not items:
        return ""
    return items[0] if len(items) == 1 else "(%s)" % " AND ".join(items)


def from_preds(preds, alias_of: Dict[str, str], single: Optional[str]) -> List[Qual]:
    """sqltext.Pred → Qual:列前缀为空时归到 single(单表)或按列名能唯一认出的那张表(alias_of: 列 → 别名)。"""
    out: List[Qual] = []
    for p in preds:
        alias = p.alias or alias_of.get(p.column) or single or ""
        ra = p.rhs_alias or (alias_of.get(p.rhs_column, "") if p.rhs_column else "")
        out.append(Qual(alias, p.column, p.op, p.rhs, ra if p.rhs_column else "", p.rhs_column))
    return out


def parse_cond(text: str, alias: str = "") -> Optional[Qual]:
    """世界 plans 小节里手写的条件(acct_no = $1、txn_time >= $2、o.cust_no = c.cust_no、status IN ($1,$2))。"""
    m = re.match(r"^\s*(?:(\w+)\.)?(\w+)\s*(=|<>|!=|>=|<=|>|<|\blike\b|\bin\b|\bis\s+null\b)\s*(.*?)\s*$", text, re.I)
    if not m:
        return None
    a, col, op, rhs = m.group(1) or alias, m.group(2).lower(), m.group(3).lower(), m.group(4)
    if op.startswith("is"):
        return Qual(a, col, "isnull", "null")
    op = "<>" if op == "!=" else op
    jm = re.match(r"^(?:(\w+)\.)?([A-Za-z_]\w*)$", rhs)
    if jm and not rhs.startswith("$") and jm.group(2).lower() not in ("null", "now", "sysdate", "current_date"):
        return Qual(a, col, op, rhs, (jm.group(1) or "").lower(), jm.group(2).lower())
    return Qual(a, col, op, rhs)
