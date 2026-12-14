"""列级统计(pg_stats 口径):按 catalog 的列名、类型、行数与最近一次收集时刻确定性生成;世界可以逐列覆盖。

世界写法(tables[] 的扩展键,全部可选):
  column_stats:
    biz_type: {n_distinct: 6, most_common_vals: "{01,02,03,04,05,06}", most_common_freqs: "{.41,.27,.12,.09,.07,.04}"}
    summary_code: {n_distinct: 1873, correlation: 0.012}
    txn_date: {span_days: 200, n_distinct: 200, correlation: 0.99}
可写的键:n_distinct、null_frac、correlation、avg_width、most_common_vals、most_common_freqs、histogram_bounds(原样覆盖),
  外加相对写法 span_days(只用于 date / timestamp / timestamptz 列):直方图以最近一次收集统计的时刻为终点往前推 N 天,
  数据均匀落在这 N 天里;终点随锚点走,不写字面日期也就不会漂移。date 列的 n_distinct 默认取 N(可另写覆盖),
  不能与 histogram_bounds 同时写。
  写法在编目录时校验(validate_overrides):列不存在、键名写错、类型或取值范围不对、高频值与频率不成对,一律报 WorldError
  并列出合法的键,不静默忽略。
口径:
  - 只有收集过统计信息的表才有行(最近一次 ANALYZE / 自动收集,取 tables[].stats 的 last_analyze / last_autoanalyze);
    数值按收集那一刻的行数算,下次收集前不变(随机种子带表、列与收集时刻)。
  - n_distinct:负数是占行数的比例(唯一列 -1),正数是绝对个数(PG 规则:估计个数超过行数 10% 记比例)。
  - 直方图 101 个边界(default_statistics_target = 100);全部取值都进了高频值的列没有直方图。
  - 宽列(平均宽度超过 1024 字节的大字段)只有 null_frac / avg_width / n_distinct,没有直方图与相关性(PG 行为)。
  - 浮点数组照基线录像的写法去掉前导 0(".125")。
"""
from __future__ import annotations

import datetime as _dt
import difflib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import noise
from ..world import WorldError

if TYPE_CHECKING:          # catalog 编目录时要调本模块的校验,运行期不反向导入
    from .catalog import Table

HIST_BOUNDS = 101
MAX_SPAN_DAYS = 36_500
_TIME_TYPES = ("date", "timestamp", "timestamptz")

# 取值不多的列:列名 → (取值, 权重)
_CATEGORIES: Dict[str, Tuple[Tuple[str, float], ...]] = {
    "acct_status": (("A", 0.931), ("C", 0.052), ("F", 0.017)),
    "status": (("DONE", 0.62), ("PAID", 0.21), ("CLOSED", 0.09), ("PENDING", 0.05), ("CANCEL", 0.03)),
    "channel": (("MOBILE", 0.58), ("ONLINE", 0.17), ("COUNTER", 0.11), ("OPENAPI", 0.07), ("ATM", 0.04), ("POS", 0.03)),
    "txn_type": (("TRFO", 0.31), ("TRFI", 0.29), ("PAY", 0.18), ("DEP", 0.08), ("WDR", 0.07), ("FEE", 0.04),
                 ("INT", 0.02), ("RFD", 0.01)),
    "msg_type": (("QRY", 0.46), ("TRF", 0.22), ("PAY", 0.17), ("AUTH", 0.09), ("NOTIFY", 0.06)),
    "fee_type": (("TRFO", 0.42), ("PAY", 0.27), ("WDR", 0.17), ("SMS", 0.09), ("MGMT", 0.05)),
    "org_status": (("1", 0.974), ("0", 0.026)),
    "org_level": (("3", 0.86), ("2", 0.12), ("1", 0.02)),
    "int_flag": (("Y", 0.051), ("N", 0.949)),
    "batch_name": (("EOD_SETTLE", 0.34), ("INT_ACCRUAL", 0.33), ("DAILY_RPT", 0.33)),
    "rate_code": (("D001", 0.62), ("D003", 0.17), ("T012", 0.11), ("T036", 0.06), ("T060", 0.04)),
}
# 引用别的实体的列:列名 → 总体个数(估计的 n_distinct 不超过它)
_POPULATION = {"acct_no": 20_000_000, "from_acct": 20_000_000, "to_acct": 20_000_000, "payer_acct": 20_000_000,
               "payee_acct": 20_000_000, "fund_acct": 2_400_000, "cust_no": 8_600_000, "org_no": 1187,
               "prod_code": 2_046, "sec_code": 4_873, "item_code": 318, "rpt_month": 37, "summary_code": 1_873}
_INSERT_TIME = re.compile(r"(^|_)(txn|trans|order|msg|create|sync|log|open|settle|int|bal|batch)_(time|date)$|^(txn|trans|order|msg)_date$")


@dataclass(frozen=True)
class ColStat:
    attname: str
    n_distinct: float
    null_frac: float
    avg_width: int
    correlation: Optional[float]
    most_common_vals: str
    most_common_freqs: str
    histogram_bounds: str


def _base_type(typ: str) -> str:
    return re.sub(r"\(.*\)", "", typ).strip().lower()


def _type_len(typ: str) -> int:
    m = re.search(r"\((\d+)", typ)
    return int(m.group(1)) if m else 0


def _freq_text(xs: Sequence[float]) -> str:
    return "{" + ",".join(("%.6g" % x).replace("0.", ".", 1) if x < 1 else "%.6g" % x for x in xs) + "}"


def _array_text(vals: Sequence[str]) -> str:
    def q(v: str) -> str:
        return '"%s"' % v if re.search(r"[\s,{}\"]", v) or v == "" else v
    return "{" + ",".join(q(v) for v in vals) + "}"


class _Gen:
    """一张表一次收集的生成器(种子 = 表 + 收集时刻)。"""

    def __init__(self, table: Table, rows: float, analyzed_at: float, analyzed_local: _dt.datetime, compat: str):
        self.table, self.rows, self.at, self.compat = table, max(rows, 1.0), analyzed_at, compat
        self.local = analyzed_local
        self.unique = {i.cols[0] for i in table.indexes if (i.unique or i.primary) and len(i.cols) == 1}

    def u(self, col: str, what: str) -> float:
        return noise.unit("colstat", self.table.qualified, col, what, round(self.at))

    # -- 各类列 -----------------------------------------------------------------

    def stat(self, col: str, typ: str, span_days: Optional[int] = None) -> ColStat:
        base = _base_type(typ)
        if span_days is not None:          # 校验过:只会出现在时间列上
            return self._time(col, typ, base, span_days)
        if base in ("text", "clob", "bytea") and col.endswith("body"):
            width = int(380 + self.u(col, "w") * 900)
            return ColStat(col, -1.0 if width < 1024 else -0.98, round(0.02 * self.u(col, "n"), 6), width, None, "", "", "")
        if col in self.unique:
            return self._unique(col, typ, base)
        if col in _CATEGORIES:
            return self._category(col, typ, _CATEGORIES[col])
        if base in ("date", "timestamp", "timestamptz"):
            return self._time(col, typ, base)
        if col in _POPULATION:
            return self._reference(col, typ, _POPULATION[col])
        if base in ("numeric", "number", "decimal"):
            return self._amount(col, typ)
        if base in ("char", "bpchar", "character") and _type_len(typ) <= 2:
            return self._category(col, typ, (("1", 0.7), ("0", 0.3)))
        return self._generic(col, typ, base)

    def _unique(self, col: str, typ: str, base: str) -> ColStat:
        if base in ("bigint", "int8", "integer", "int", "int4"):
            lo = int(10_000 + self.u(col, "lo") * 90_000)
            bounds = self._int_bounds(col, lo, lo + int(self.rows * (1.0 + self.u(col, "gap") * 0.08)))
            corr = 0.985 + self.u(col, "c") * 0.0149
            return ColStat(col, -1.0, 0.0, 8 if "8" in base or base == "bigint" else 4, round(corr, 6), "", "",
                           _array_text([str(b) for b in bounds]))
        width = self._width(col, typ, base)
        bounds = self._code_bounds(col, width - 1)
        return ColStat(col, -1.0, 0.0, width, round(0.12 + self.u(col, "c") * 0.4, 6), "", "", _array_text(bounds))

    def _category(self, col: str, typ: str, cats: Tuple[Tuple[str, float], ...]) -> ColStat:
        jit = [w * (0.9 + 0.2 * self.u(col, v)) for v, w in cats]
        total = sum(jit)
        pairs = sorted(zip([v for v, _ in cats], [w / total for w in jit]), key=lambda p: -p[1])
        width = self._width(col, typ, _base_type(typ))
        corr = round((self.u(col, "c") - 0.5) * 0.3, 6)
        return ColStat(col, float(len(cats)), 0.0, width, corr, _array_text([v for v, _ in pairs]),
                       _freq_text([f for _, f in pairs]), "")

    def _time(self, col: str, typ: str, base: str, span_days: Optional[int] = None) -> ColStat:
        """时间列:直方图终点是收集时刻。世界给了 span_days 时跨度取它、边界均匀(数据均匀落在这 N 天里);
        没给时跨度按列名随机 400–820 天,插入时间类的列近期边界偏密(业务量逐年增长的样子)。"""
        given = span_days is not None
        span = span_days if given else 400 + int(self.u(col, "span") * 420)
        end = self._at_dt()
        start = end - _dt.timedelta(days=span)
        is_date = base == "date"
        insert_like = bool(_INSERT_TIME.search(col))
        nd = float(span) if is_date else -round(0.35 + self.u(col, "nd") * 0.6, 6)
        null = 0.0 if insert_like or col.startswith("create") else round(self.u(col, "null") * 0.04, 6)
        corr = (0.94 + self.u(col, "c") * 0.059) if insert_like else (0.18 + self.u(col, "c") * 0.5)
        skew = 0.85 if insert_like and not given else 1.0
        bounds = []
        for i in range(HIST_BOUNDS):
            x = start + (end - start) * (i / (HIST_BOUNDS - 1.0)) ** skew
            if is_date:
                x = x.replace(hour=0, minute=0, second=0, microsecond=0)
            else:
                x = x.replace(microsecond=int(self.u(col, "us%d" % i) * 999999))
            bounds.append(x.strftime("%Y-%m-%d %H:%M:%S" + ("" if is_date else ".%f")))
        width = 8 if base != "date" or self.compat == "A" else 4
        return ColStat(col, nd, null, width, round(corr, 6), "", "", _array_text(sorted(set(bounds))))

    def _reference(self, col: str, typ: str, population: int) -> ColStat:
        est = min(population, self.rows) * (0.28 + self.u(col, "nd") * 0.45)
        if population < 5000:
            est = float(population)
        nd = -round(est / self.rows, 6) if est > 0.1 * self.rows else float(int(est))
        width = self._width(col, typ, _base_type(typ))
        mcv = mcf = ""
        if population < 5000:
            top = sorted(self._codes(col, width - 1, 12), key=lambda v: self.u(col, "rank" + v))[:10]
            freqs = sorted([(1.0 / population) * (1.6 + self.u(col, "f" + v) * 1.4) for v in top], reverse=True)
            mcv, mcf = _array_text(top), _freq_text(freqs)
        return ColStat(col, nd, 0.0, width, round((self.u(col, "c") - 0.5) * 0.24, 6), mcv, mcf,
                       _array_text(self._code_bounds(col, width - 1)))

    def _amount(self, col: str, typ: str) -> ColStat:
        hi = 10 ** (3 + int(self.u(col, "mag") * 4))
        bounds = sorted({"%.2f" % (hi * ((i / (HIST_BOUNDS - 1.0)) ** 2.4) + self.u(col, "b%d" % i)) for i in range(HIST_BOUNDS)},
                        key=float)
        return ColStat(col, -round(0.18 + self.u(col, "nd") * 0.5, 6), round(self.u(col, "null") * 0.003, 6),
                       int(5 + self.u(col, "w") * 4), round((self.u(col, "c") - 0.5) * 0.06, 6), "", "",
                       _array_text(bounds))

    def _generic(self, col: str, typ: str, base: str) -> ColStat:
        width = self._width(col, typ, base)
        null = round(0.18 + self.u(col, "null") * 0.3, 6) if col in ("memo", "remark", "ref_no") else 0.0
        if base in ("bigint", "int8", "integer", "int", "int4", "smallint"):
            bounds = [str(b) for b in self._int_bounds(col, 1, int(self.rows * 0.4) + 10)]
        else:
            bounds = self._code_bounds(col, max(4, width - 1))
        return ColStat(col, -round(0.4 + self.u(col, "nd") * 0.55, 6), null, width,
                       round((self.u(col, "c") - 0.5) * 0.08, 6), "", "", _array_text(bounds))

    # -- 取值样子 ---------------------------------------------------------------

    def _at_dt(self) -> _dt.datetime:
        return self.local

    def _width(self, col: str, typ: str, base: str) -> int:
        n = _type_len(typ)
        if base in ("char", "bpchar", "character"):
            return max(1, n) + 1
        if base in ("varchar", "varchar2", "character varying", "nvarchar2"):
            fill = {"acct_no": 19, "from_acct": 19, "to_acct": 19, "payer_acct": 19, "payee_acct": 19, "cust_no": 12,
                    "org_no": 6, "ref_no": 24}.get(col, int(n * (0.35 + self.u(col, "fill") * 0.4)) or 4)
            return min(n or fill, fill) + 1
        return {"bigint": 8, "int8": 8, "integer": 4, "int": 4, "int4": 4, "smallint": 2}.get(base, 8)

    def _int_bounds(self, col: str, lo: int, hi: int) -> List[int]:
        step = max(1, (hi - lo) // (HIST_BOUNDS - 1))
        out = [lo + i * step + int(self.u(col, "j%d" % i) * step * 0.3) for i in range(HIST_BOUNDS)]
        return sorted(set(out))

    def _codes(self, col: str, length: int, n: int) -> List[str]:
        length = max(3, min(length, 19))
        head = {"org_no": "1", "prod_code": "P", "sec_code": "6", "item_code": "I"}.get(col, "6")
        return ["%s%0*d" % (head, length - 1, int(self.u(col, "code%d" % i) * 10 ** (length - 1))) for i in range(n)]

    def _code_bounds(self, col: str, length: int) -> List[str]:
        return sorted(set(self._codes(col, length, HIST_BOUNDS)))


# -- 世界覆盖写法的校验 ---------------------------------------------------------------

def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_n_distinct(v: Any) -> str:
    if not _is_number(v) or v == 0 or v < -1:
        return "要写非 0 的数字:正数是取值个数,负数是占行数的比例(-1 到 0 之间,唯一列 -1)"
    return ""


def _check_null_frac(v: Any) -> str:
    return "" if _is_number(v) and 0 <= v <= 1 else "要写 0 到 1 之间的数字"


def _check_correlation(v: Any) -> str:
    return "" if v is None or (_is_number(v) and -1 <= v <= 1) else "要写 -1 到 1 之间的数字(宽列没有相关性写 null)"


def _check_avg_width(v: Any) -> str:
    return "" if _is_int(v) and v >= 1 else "要写正整数(字节)"


def _check_array(v: Any) -> str:
    if v is None or v == "":
        return ""
    if not isinstance(v, str):
        return "要写数组文本字符串,如 \"{A,B,C}\""
    s = v.strip()
    return "" if len(s) >= 2 and s[0] == "{" and s[-1] == "}" else "数组文本要用花括号包起来,如 \"{A,B,C}\""


def _check_span_days(v: Any) -> str:
    return "" if _is_int(v) and 1 <= v <= MAX_SPAN_DAYS else "要写 1 到 %d 之间的整数天数" % MAX_SPAN_DAYS


# 可写的键 → 取值检查(返回空串表示没问题);报错时按这个顺序列出合法的键
_CHECKS: Dict[str, Callable[[Any], str]] = {
    "n_distinct": _check_n_distinct, "null_frac": _check_null_frac, "correlation": _check_correlation,
    "avg_width": _check_avg_width, "most_common_vals": _check_array, "most_common_freqs": _check_array,
    "histogram_bounds": _check_array, "span_days": _check_span_days,
}


def _hint(name: str, choices: Sequence[str]) -> str:
    near = difflib.get_close_matches(name, list(choices), n=1, cutoff=0.6)
    return "(是不是想写 %s?)" % near[0] if near else ""


def _check_mcv(where: str, over: Mapping[str, Any]) -> None:
    has_vals, has_freqs = "most_common_vals" in over, "most_common_freqs" in over
    if has_vals != has_freqs:
        raise WorldError("%s 的 most_common_vals 与 most_common_freqs 要成对写" % where)
    if not has_vals:
        return
    from .sqlplan_colstats import parse_array      # 那边在模块级导入本模块,这里用时再导,避免循环导入
    vals, freqs = parse_array(over["most_common_vals"] or ""), parse_array(over["most_common_freqs"] or "")
    if len(vals) != len(freqs):
        raise WorldError("%s 的 most_common_vals 有 %d 个、most_common_freqs 有 %d 个,个数要一样"
                         % (where, len(vals), len(freqs)))
    try:
        nums = [float(f) for f in freqs]
    except ValueError:
        raise WorldError("%s 的 most_common_freqs 要全是数字:%r" % (where, over["most_common_freqs"])) from None
    if any(f < 0 or f > 1 for f in nums) or sum(nums) > 1 + 1e-6:
        raise WorldError("%s 的 most_common_freqs 每个要在 0 到 1 之间、合计不超过 1:%r" % (where, over["most_common_freqs"]))


def _check_column(qualified: str, col: str, typ: str, over: Any) -> Dict[str, Any]:
    where = "表 %s 列 %s 的 column_stats" % (qualified, col)
    if not isinstance(over, Mapping):
        raise WorldError("%s 要写成 {键: 值}:%r" % (where, over))
    for key in over:
        if key not in _CHECKS:
            raise WorldError("%s 有不认识的键 %s%s;合法的键:%s" % (where, key, _hint(str(key), list(_CHECKS)),
                                                                ", ".join(_CHECKS)))
    for key, val in over.items():
        problem = _CHECKS[key](val)
        if problem:
            raise WorldError("%s.%s 写法不对(%s):%r" % (where, key, problem, val))
    if "span_days" in over:
        if _base_type(typ) not in _TIME_TYPES:
            raise WorldError("%s 写了 span_days,但 %s 是 %s 列;span_days 只能用在 %s 列上"
                             % (where, col, typ, " / ".join(_TIME_TYPES)))
        if "histogram_bounds" in over:
            raise WorldError("%s 的 span_days 与 histogram_bounds 只能写一个(span_days 按收集时刻生成直方图)" % where)
    _check_mcv(where, over)
    return dict(over)


def validate_overrides(qualified: str, columns: Sequence[Tuple[str, str]], spec: Any) -> Dict[str, Dict[str, Any]]:
    """检查 tables[].column_stats 的写法,返回 {列名: {键: 值}}(新字典);写错报 WorldError,列出合法的键或列。"""
    if spec is None:
        return {}
    if not isinstance(spec, Mapping):
        raise WorldError("表 %s 的 column_stats 要写成 {列名: {键: 值}}:%r" % (qualified, spec))
    types = {str(c): str(t) for c, t in columns}
    out: Dict[str, Dict[str, Any]] = {}
    for col, over in spec.items():
        name = str(col)
        if name not in types:
            raise WorldError("表 %s 的 column_stats 写了没有的列 %s%s;这张表的列:%s"
                             % (qualified, name, _hint(name, list(types)), ", ".join(types)))
        out[name] = _check_column(qualified, name, types[name], over)
    return out


def _apply(stat: ColStat, over: Mapping[str, Any]) -> ColStat:
    vals = dict(stat.__dict__)
    for k in ("n_distinct", "null_frac", "correlation"):
        if k in over:
            vals[k] = None if over[k] is None else float(over[k])
    if "avg_width" in over:
        vals["avg_width"] = int(over["avg_width"])
    for k in ("most_common_vals", "most_common_freqs", "histogram_bounds"):
        if k in over:
            vals[k] = str(over[k] or "")
    return ColStat(**vals)


def column_stats(table: Table, rows: float, analyzed_at: Optional[float], analyzed_local: Optional[_dt.datetime],
                 compat: str = "A") -> List[ColStat]:
    """一张表的列统计;没收集过(analyzed_at 为 None)返回空。analyzed_local 是收集时刻的本地时间(直方图里的日期以它为终点)。"""
    if analyzed_at is None or analyzed_local is None:
        return []
    overrides = validate_overrides(table.qualified, table.columns, table.extra.get("column_stats"))
    gen = _Gen(table, rows, analyzed_at, analyzed_local, compat)
    out = []
    for col, typ in table.columns:
        over = overrides.get(col, {})
        out.append(_apply(gen.stat(col, typ, over.get("span_days")), over))
    return out
