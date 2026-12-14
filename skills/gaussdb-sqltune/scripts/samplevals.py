"""没给绑定值时,按列类型与列统计给占位符挑贴近现场的合成值,让估算计划别离谱。

原先纯按文本猜：日期一律填同一个固定日期，等值一律 1 / 'test'。两类后果：
  - 范围条件 `日期列 >= ?` 填的固定日期早于统计里最早的值，整棵索引全扫，估算比真实的「近几天」大几十倍；
  - `日期列 >= ? AND 日期列 < ?` 上下界填成同一个值，成了空区间，计划失去意义。

列的种类只看列类型（catalog）、直方图边界的样子、或 `TIMESTAMP ?` 这类带类型的字面量，不看列名。
取值规则（有列统计时）：
  - 日期 / 时间戳的范围取直方图最近 7 天：下界 = 直方图上界往前 7 天（不早于直方图下界），上界 = 直方图上界；
    只有上界（`col < ?`）时取直方图中位边界。
  - 数值的范围：上下界都有时取 45% / 55% 分位边界，只有下界取 90% 分位，只有上界取 10% 分位（各选约一成）。
  - 等值 / IN：取高频值（IN 列表依次取前几个）；没有高频值时取直方图中间那个边界，那是真实存在的取值。
  - COALESCE / NVL 的兜底参数：语句历史把原文里的常量归一化成了 ?，原值取不到；第一个参数是聚合时按惯例取 0。
没有列统计时：日期 / 时间戳的范围取当前日期往前 7 天、等值取当前日期，数值范围的上下界取不同的值（0 到 1000）；
其余交回 placeholder 的类型与文本规则。

每个值怎么来的写进报告的「取值依据」列。真实取值优先：--bind（用户原话里的值）> 语句历史记下的绑定参数
（track_stmt_parameter = on，见 recorded_params）> 列统计 > 列类型 > 文本规则；能拿到原文（正在执行的会话）时，
先用原文还原被归一化的常量，见 restore_literals。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import placeholder
import selectivity

WINDOW_DAYS = 7
_PAIR_QUANTILES = (0.45, 0.55)
_LOWER_ONLY_QUANTILE = 0.90
_UPPER_ONLY_QUANTILE = 0.10
_NO_STATS_NUMERIC_PAIR = ("0", "1000")
_FALLBACK_FUNCS = ("coalesce", "nvl", "ifnull", "isnull")
_AGG_HEAD_RE = re.compile(r"^\s*(sum|count|avg|min|max)\s*\(", re.I)
_TIME_RE = re.compile(r"^\s*(\d{4}-\d{1,2}-\d{1,2})(?:[ T](\d{1,2}:\d{2}(?::\d{2})?))?(?:\.\d+)?"
                      r"\s*([+-]\d{2}(?::?\d{2})?)?\s*$")
_BETWEEN_SECOND_RE = re.compile(r"\bbetween\s+(?:\?|\$\d+|:\d+|'(?:''|[^'])*'|[-+]?\d+(?:\.\d+)?)\s+and$")
_FROM_ITEM_RE = re.compile(
    r"\b(?:from|join)\s+((?:\"?[a-z_][a-z0-9_$]*\"?\.)?\"?([a-z_][a-z0-9_$]*)\"?)"
    r"(?:\s+(?:as\s+)?(?!(?:on|where|join|left|right|inner|full|cross|natural|group|order|limit|using|union)\b)"
    r"([a-z_][a-z0-9_$]*))?", re.I)
# `col >= TIMESTAMP ?` / `col < DATE ?`：带类型的字面量，类型关键字不是列名
_TYPED_TAIL_RE = re.compile(r"\b(date|timestamp(?:tz)?(?:\s+with(?:out)?\s+time\s+zone)?)\s*$", re.I)
_TIME_KIND, _NUMBER_KIND = "time", "number"

SYNTHETIC_CAVEAT = ("**计划基于合成参数，代价量级不代表真实执行。** 每个值怎么取的见下表「取值依据」列；"
                    "拿到真实参数（用户原话、应用日志）后用 `--bind` 按位置重跑。")
_HOW_BY_SOURCE = {
    "bind": "--bind 给的真实值",
    "type": "按列类型给的占位值，不看数据分布",
    "rule": "按上下文的文本规则猜的，不看数据分布",
    "rule-format-followup": "按上下文的文本规则猜的，不看数据分布",
    "default": "没有可用的规则，兜底值",
    "fallback": "首个合成值被数据库按类型拒绝，按报错里的类型换的值",
}
REAL_SOURCES = frozenset({"bind", "history"})       # 真实值：用户给的、语句历史记下的
# openGauss instr_unique_sql.cpp SetParamsFromParams：开 track_stmt_parameter 后语句历史的 query 末尾是
# ";" + " parameters: $1 = '…', $2 = NULL"（值按类型输出函数的文本加单引号，内部单引号双写；空值写 NULL）
_PARAM_ITEM = r"\$(\d+)\s*=\s*('(?:[^']|'')*'|NULL)"
_RECORDED_RE = re.compile(r";\s*parameters:\s*(%s(?:\s*,\s*%s)*)\s*$" % (_PARAM_ITEM, _PARAM_ITEM), re.S)
_PARAM_ITEM_RE = re.compile(_PARAM_ITEM)


@dataclass(frozen=True)
class Hint:
    value: str      # 代进 SQL 的字面量（已按类型加好引号）
    how: str        # 取值依据，给报告
    source: str = "stats"   # 报告 Source 列：stats = 取自列统计；rule = 没有列统计时按规则给的；
                            # history = 语句历史记下的真实参数


@dataclass(frozen=True)
class _Slot:
    column: str
    qualifier: str
    role: str       # eq / lower / upper / fallback / other
    in_index: int = 0
    typed: str = ""     # `TIMESTAMP ?` 里的类型关键字（小写），没有就空串


# --- 对外 --------------------------------------------------------------------

def choose(sql_text: str, types: Sequence[Optional[str]], stats: Mapping[str, selectivity.ColumnStats],
           today: Optional[date] = None) -> List[Optional[Hint]]:
    """每个占位符一个 Hint（与 placeholder 的顺序对齐）；没有合适规则的位置给 None，交回文本规则。"""
    today = today or date.today()
    slots = [_slot(ctx) for ctx in placeholder.placeholder_contexts(sql_text)]
    paired = _paired_columns(slots)
    out: List[Optional[Hint]] = []
    for i, slot in enumerate(slots):
        typ = (types[i] if i < len(types) else None) or slot.typed or None
        stat = _stat_for(stats, slot)
        out.append(_hint(slot, typ, stat, (slot.qualifier, slot.column) in paired, today))
    return out


def stats_index(rows, sql_text: str) -> Dict[str, selectivity.ColumnStats]:
    """列统计按「表.列」「别名.列」，以及跨表无歧义的「列」建索引。解析不了的行跳过。"""
    by_table: Dict[str, selectivity.ColumnStats] = {}
    tables_of: Dict[str, set] = {}
    for row in rows or []:
        try:
            stat = selectivity.from_row(row)
        except selectivity.SelectivityError:
            continue
        table, column = stat.table.lower().rsplit(".", 1)[-1], stat.column.lower()
        by_table["%s.%s" % (table, column)] = stat
        tables_of.setdefault(column, set()).add(table)
    out = dict(by_table)
    for alias, table in _aliases(sql_text).items():
        for column in tables_of:
            if "%s.%s" % (table, column) in by_table:
                out["%s.%s" % (alias, column)] = by_table["%s.%s" % (table, column)]
    for column, tables in tables_of.items():
        if len(tables) == 1:
            out[column] = by_table["%s.%s" % (next(iter(tables)), column)]
    return out


def recorded_params(history_text: str) -> Tuple[str, List[str]]:
    """(去掉参数尾巴的 SQL, 按 $n 编号排好的参数字面量)。没有记参数就原样返回、参数为空。

    字面量保持记录里的写法（'…' 或 NULL），直接能代进 SQL；编号不连续（$1、$3）时视为记录不完整，不用。
    """
    text = history_text or ""
    match = _RECORDED_RE.search(text)
    if not match:
        return text, []
    items = {int(n): v for n, v in _PARAM_ITEM_RE.findall(match.group(1))}
    if sorted(items) != list(range(1, len(items) + 1)):
        return text, []
    return text[:match.start()].rstrip(), [items[k] for k in sorted(items)]


def history_hints(sql_text: str, recorded: Sequence[str]) -> List[Optional[Hint]]:
    """语句历史记下的参数按 $n 编号对到各占位符（同一个 $1 出现两次就两处都用它）；? 与对不上的位置给 None。"""
    out: List[Optional[Hint]] = []
    for start, end in placeholder._find_all_placeholder_positions(sql_text or ""):
        token = sql_text[start:end]
        k = int(token[1:]) if token.startswith("$") else 0
        out.append(Hint(recorded[k - 1], "语句历史记下的真实参数（track_stmt_parameter）", "history")
                   if 0 < k <= len(recorded) else None)
    return out


def merged(primary: Sequence[Optional[Hint]], fallback: Sequence[Optional[Hint]]) -> List[Optional[Hint]]:
    """逐位置取第一个不是 None 的。"""
    size = max(len(primary), len(fallback))
    return [(primary[i] if i < len(primary) else None) or (fallback[i] if i < len(fallback) else None)
            for i in range(size)]


def restore_literals(history_text: str, activity_text: str) -> Optional[str]:
    """语句历史把常量归一化成了 ? 时，用正在执行的会话里的原文（pg_stat_activity.query）还原。

    只在两份文本归一化之后逐字相同时才用原文（绑定参数 $n 两边都保留），对不上就返回 None，不猜。
    """
    if not activity_text or "?" not in (history_text or ""):
        return None
    if _normalized(activity_text) != _normalized(history_text):
        return None
    return activity_text.strip()


def restored_note(history_text: str) -> str:
    count = len([s for s, e in placeholder._find_all_placeholder_positions(history_text)
                 if history_text[s:e] == "?"])
    return ("语句历史把 %d 个原文常量归一化成了 ?；已按正在执行的会话里的原文（pg_stat_activity.query）还原，"
            "这些位置不再是合成值。" % count)


def how_text(sub) -> str:
    return getattr(sub, "how", "") or _HOW_BY_SOURCE.get(sub.source, sub.source)


# --- 角色 --------------------------------------------------------------------

def _slot(left_ctx: str) -> _Slot:
    if _is_fallback_arg(left_ctx):
        return _Slot("", "", "fallback")
    typed = _TYPED_TAIL_RE.search(left_ctx)
    if typed:                                    # 去掉类型关键字再找列与比较符
        left_ctx = left_ctx[:typed.start()]
    column = placeholder.comparison_column(left_ctx) or ""
    trimmed = left_ctx.lower().rstrip()
    role, in_index = _role(trimmed)
    return _Slot(column, _qualifier(left_ctx, column), role, in_index,
                 re.sub(r"\s+", " ", typed.group(1).lower()) if typed else "")


def _role(trimmed: str) -> Tuple[str, int]:
    if placeholder.is_arithmetic_context(trimmed):
        return "other", 0
    in_list = placeholder._IN_LIST_TAIL_RE.search(trimmed)
    if in_list:
        return "eq", in_list.group(0).count(",")
    if _BETWEEN_SECOND_RE.search(trimmed):
        return "upper", 0
    if placeholder._ends_with_keyword(trimmed, "between"):
        return "lower", 0
    for op, role in ((">=", "lower"), ("<=", "upper"), ("<>", "other"), ("!=", "other"),
                     (">", "lower"), ("<", "upper"), ("=", "eq")):
        if trimmed.endswith(op):
            return role, 0
    return "other", 0


def _qualifier(left_ctx: str, column: str) -> str:
    if not column:
        return ""
    found = re.findall(r'([a-z_][a-z0-9_$]*)"?\s*\.\s*"?%s\b' % re.escape(column), left_ctx.lower())
    return found[-1] if found else ""


def _is_fallback_arg(left_ctx: str) -> bool:
    """占位符是不是 COALESCE / NVL 的非首个参数，且第一个参数是聚合（COALESCE(sum(x), ?)）。"""
    depth = 0
    for i in range(len(left_ctx) - 1, -1, -1):
        ch = left_ctx[i]
        if ch == ")":
            depth += 1
        elif ch == "(":
            if depth:
                depth -= 1
                continue
            head = re.search(r"([a-z_][a-z0-9_]*)\s*$", left_ctx[:i].lower())
            inner = left_ctx[i + 1:]
            return bool(head and head.group(1) in _FALLBACK_FUNCS
                        and _has_top_comma(inner) and _AGG_HEAD_RE.match(inner))
    return False


def _has_top_comma(text: str) -> bool:
    depth = 0
    for ch in text:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            return True
    return False


def _paired_columns(slots: Sequence[_Slot]) -> set:
    lower = {(s.qualifier, s.column) for s in slots if s.role == "lower" and s.column}
    upper = {(s.qualifier, s.column) for s in slots if s.role == "upper" and s.column}
    return lower & upper


def _stat_for(stats: Mapping[str, selectivity.ColumnStats], slot: _Slot):
    if not slot.column:
        return None
    if slot.qualifier and "%s.%s" % (slot.qualifier, slot.column) in stats:
        return stats["%s.%s" % (slot.qualifier, slot.column)]
    return stats.get(slot.column)


# --- 取值 --------------------------------------------------------------------

def _hint(slot: _Slot, typ, stat, paired: bool, today: date) -> Optional[Hint]:
    if slot.role == "fallback":
        return Hint("0", "语句历史把原文里的常量归一化成了 ?，原值取不到；COALESCE / NVL 的兜底值按惯例取 0"
                         "（只影响输出列，不影响计划）", "rule")
    if slot.role == "eq":
        return _eq_hint(slot, typ, stat, today)
    if slot.role in ("lower", "upper"):
        kind = _kind(typ, stat)
        if kind == _TIME_KIND:
            return _time_hint(slot, typ, stat, paired, today)
        if kind == _NUMBER_KIND:
            return _number_hint(slot, typ, stat, paired)
    return None


def _eq_hint(slot: _Slot, typ, stat, today: date) -> Optional[Hint]:
    if stat is None:
        if _kind(typ, None) != _TIME_KIND:
            return None
        text = today.isoformat() if (typ or "").strip().lower() == "date" else today.isoformat() + " 00:00:00"
        return Hint(_literal(text, typ), "%s 没有列统计：等值取当前日期" % (slot.column or "该位置"), "rule")
    if stat.mcv:
        k = min(slot.in_index, len(stat.mcv) - 1)
        return Hint(_literal(stat.mcv[k], typ), "%s 的高频值第 %d 个（占 %.4g%% 的行）"
                    % (slot.column, k + 1, stat.mcv_freqs[k] * 100.0))
    if stat.histogram:
        k = min(len(stat.histogram) // 2 + slot.in_index, len(stat.histogram) - 1)
        return Hint(_literal(stat.histogram[k], typ),
                    "%s 没有高频值，取直方图中间的边界（真实存在的取值，选择率约 1/n_distinct）" % slot.column)
    return None


def _time_hint(slot: _Slot, typ, stat, paired: bool, today: date) -> Hint:
    bounds = [_parse_time(h) for h in (stat.histogram if stat else [])]
    if len(bounds) < 2 or not all(bounds):
        return _time_without_stats(slot, typ, today)
    if slot.role == "upper" and not paired:
        moment, fmt = bounds[len(bounds) // 2]
        return Hint(_literal(_fmt(moment, fmt), typ),
                    "%s 直方图中位边界（只有上界的范围取中段，约一半的行）" % slot.column)
    last, fmt = bounds[-1]
    if slot.role == "upper":
        return Hint(_literal(_fmt(last, fmt), typ), "%s 直方图上界（与下界合起来是直方图最近 %d 天）"
                    % (slot.column, WINDOW_DAYS))
    start = max(bounds[0][0], last - timedelta(days=WINDOW_DAYS))
    return Hint(_literal(_fmt(start, fmt), typ),
                "%s 直方图上界 %s 往前 %d 天（直方图最近一段，不落在全部数据之外）"
                % (slot.column, _fmt(last, fmt), WINDOW_DAYS))


def _time_without_stats(slot: _Slot, typ, today: date) -> Hint:
    day = today if slot.role == "upper" else today - timedelta(days=WINDOW_DAYS)
    text = day.isoformat() if (typ or "").strip().lower() == "date" else day.isoformat() + " 00:00:00"
    return Hint(_literal(text, typ), "%s 没有列统计：%s取当前日期%s"
                % (slot.column, "上界" if slot.role == "upper" else "下界",
                   "" if slot.role == "upper" else "往前 %d 天" % WINDOW_DAYS), "rule")


def _number_hint(slot: _Slot, typ, stat, paired: bool) -> Optional[Hint]:
    hist = [h for h in (stat.histogram if stat else []) if _is_number(h)]
    if stat is not None and len(hist) >= 2 and len(hist) == len(stat.histogram):
        if paired:
            lo, hi = _distinct_pair(hist, *(round(q * (len(hist) - 1)) for q in _PAIR_QUANTILES))
            idx, quantile = (lo, _PAIR_QUANTILES[0]) if slot.role == "lower" else (hi, _PAIR_QUANTILES[1])
        else:
            quantile = _LOWER_ONLY_QUANTILE if slot.role == "lower" else _UPPER_ONLY_QUANTILE
            idx = round(quantile * (len(hist) - 1))
        return Hint(_literal(hist[idx], typ), "%s 直方图 %d%% 分位的边界（%s）"
                    % (slot.column, round(quantile * 100), "上下界合起来约一成的行" if paired else "约一成的行"))
    if paired:
        value = _NO_STATS_NUMERIC_PAIR[0 if slot.role == "lower" else 1]
        return Hint(_literal(value, typ), "%s 没有列统计：上下界取不同的值（%s 到 %s），区间宽度是随手给的"
                    % (slot.column, *_NO_STATS_NUMERIC_PAIR), "rule")
    return None


def _distinct_pair(values: Sequence[str], lo: int, hi: int) -> Tuple[int, int]:
    while hi < len(values) - 1 and float(values[hi]) <= float(values[lo]):
        hi += 1
    while lo > 0 and float(values[lo]) >= float(values[hi]):
        lo -= 1
    return lo, hi


def _kind(typ, stat) -> str:
    """列的种类：先看列类型，再看直方图边界长什么样；都没有就不知道（不按列名猜）。"""
    t = (typ or "").strip().lower()
    if t == "date" or t.startswith("timestamp") or t == "smalldatetime":
        return _TIME_KIND
    if placeholder.is_numeric_type(t):
        return _NUMBER_KIND
    if t:
        return ""
    hist = stat.histogram if stat else []
    if hist and all(_parse_time(h) for h in hist):
        return _TIME_KIND
    if hist and all(_is_number(h) for h in hist):
        return _NUMBER_KIND
    return ""


# --- 文本 --------------------------------------------------------------------

def _literal(value: str, typ) -> str:
    """数值列裸写；其余一律加引号（类型不明时加引号也安全：'123' 能隐式转成整数，裸 123 比不了 varchar）。"""
    if placeholder.is_numeric_type(typ) and _is_number(value):
        return value
    return "'" + str(value).replace("'", "''") + "'"


def _is_number(text: str) -> bool:
    return bool(re.match(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$", (text or "").strip()))


def _parse_time(text: str):
    """返回 (datetime, 原写法)：原写法是 date / datetime 加上时区后缀，生成的新值照它的样子写。"""
    match = _TIME_RE.match(text or "")
    if not match:
        return None
    day, clock, zone = match.groups()
    hms = ((clock or "0:0").split(":") + ["0"])[:3]          # HH:MM 与 HH:MM:SS 两种写法
    try:
        moment = datetime.strptime("%s %s:%s:%s" % (day, *hms), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return moment, ("datetime" if clock else "date", zone or "")


def _fmt(moment: datetime, fmt) -> str:
    shape, zone = fmt
    body = moment.strftime("%Y-%m-%d %H:%M:%S" if shape == "datetime" else "%Y-%m-%d")
    return body + zone


def _aliases(sql_text: str) -> Dict[str, str]:
    """FROM / JOIN 后的「表 别名」。逗号分隔的 FROM 列表只认第一项（其余靠列名无歧义）。"""
    out: Dict[str, str] = {}
    for match in _FROM_ITEM_RE.finditer(sql_text or ""):
        table, alias = match.group(2).lower(), (match.group(3) or "").lower()
        out[table] = table
        if alias:
            out[alias] = table
    return out


_QUOTED_RE = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_NUM_LIT_RE = re.compile(r"(?<![$\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])")


def _normalized(text: str) -> str:
    """统计视图的归一化口径：字符串常量、引号外的数字常量换成 ?，$n 保留；空白压成一个。

    ? 前面的正负号一律去掉：负数常量归一化成 ? 还是 -?（待核实），两边按同一口径折叠后都能比上。
    """
    out, pos = [], 0
    for match in _QUOTED_RE.finditer(text or ""):
        out.append(_NUM_LIT_RE.sub("?", text[pos:match.start()]))
        out.append("?" if match.group(0).startswith("'") else match.group(0))
        pos = match.end()
    out.append(_NUM_LIT_RE.sub("?", (text or "")[pos:]))
    folded = re.sub(r"[-+]\s*\?", "?", "".join(out))
    return re.sub(r"\s+", " ", folded).strip().rstrip(";").strip()
