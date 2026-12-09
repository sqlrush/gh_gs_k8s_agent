"""没给绑定值时占位符的合成值:按列类型与列统计取贴近现场的值(samplevals.choose)。

原先纯按文本猜,两类后果:
  - 范围条件 `日期列 >= ?` 填固定的老日期,早于统计里最早的值,整棵索引全扫,估算比真实的「近几天」大几十倍;
  - `日期列 >= ? AND 日期列 < ?` 上下界填成同一个值,空区间,计划失去意义。

规则对所有归一化语句通用:列的种类只看列类型、直方图边界、带类型的字面量(TIMESTAMP ?),不看列名。
大表的统计取自 fixtures/range_date_col_stats.json(日期列打头建索引的 6 亿行表);其余形状的统计在用例里现造。
代入顺序、原文还原、报告见 test_sqltune_samplevals_report_units.py。
"""
import json
import pathlib
import sys
import types
from datetime import date

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import placeholder  # noqa: E402
import samplevals  # noqa: E402
import selectivity  # noqa: E402

_FIXTURE = json.loads((pathlib.Path(__file__).parent / "fixtures" / "range_date_col_stats.json")
                      .read_text(encoding="utf-8"))
_TYPES = _FIXTURE["column_types"]
TODAY = date(2026, 12, 9)
TABLE_ROWS = _FIXTURE["table"]["tuples"]

# 语句历史里的文本:字面常量被归一化成 ?,绑定参数保留 $n
RECENT_SUM = ("SELECT count(*), COALESCE(sum(amt), ?) FROM ledger.t_entry "
              "WHERE holder_no = $1 AND entry_kind = ? AND entry_day >= $2")
JOIN_RANGE = ("SELECT t.entry_id, t.amt, a.holder_name FROM ledger.t_entry t "
              "JOIN ledger.t_holder a ON a.holder_no = t.holder_no "
              "WHERE t.site_no = $1 AND t.entry_day >= $2 AND t.entry_day < $3 AND t.amt >= ? "
              "ORDER BY t.amt DESC")


def _rows(table="t_entry", overrides=None):
    out = []
    for r in _FIXTURE["column_stats"]:
        row = dict(r, **(overrides or {}).get(r["attname"], {}))
        out.append(types.SimpleNamespace(table=table, column=row["attname"], **{
            k: row[k] for k in ("n_distinct", "null_frac", "avg_width", "correlation",
                                "most_common_vals", "most_common_freqs", "histogram_bounds")}))
    return out


def _types_for(sql, column_types=None):
    known = _TYPES if column_types is None else column_types
    cols = [placeholder.comparison_column(c) for c in placeholder.placeholder_contexts(sql)]
    return [known.get(c) if c else None for c in cols]


def _choose(sql, stats=None, today=TODAY):
    stats = samplevals.stats_index(_rows(), sql) if stats is None else stats
    return samplevals.choose(sql, _types_for(sql), stats, today=today)


def _hist(column):
    stat = next(r for r in _FIXTURE["column_stats"] if r["attname"] == column)
    return selectivity.parse_pg_array(stat["histogram_bounds"])


def _stat_row(table, column, hist="", mcv="", freqs="", n_distinct=100.0):
    return types.SimpleNamespace(table=table, column=column, n_distinct=n_distinct, null_frac=0.0,
                                 avg_width=8, correlation=0.5, most_common_vals=mcv,
                                 most_common_freqs=freqs, histogram_bounds=hist)


# --- 日期列打头索引的大表:聚合 + 等值 + 日期下界 -----------------------------------

def test_recent_sum_gets_recent_week_frequent_value_and_a_real_key():
    fallback, holder, kind, day = _choose(RECENT_SUM)
    assert fallback.value == "0" and "归一化" in fallback.how and fallback.source == "rule"
    assert holder.value.startswith("'") and holder.value.strip("'") in _hist("holder_no")
    assert "直方图" in holder.how
    assert kind.value == "'K1'" and "高频值" in kind.how and "31" in kind.how
    assert day.value == "'2026-12-02 00:00:00'" and "7 天" in day.how


def test_synthetic_scan_lands_in_the_seven_day_order_of_magnitude():
    """合成下界扫到的索引项与「均匀分布下 7 天的量」(行数 × 7 / 不同日期数)同一个数量级,远小于全表。"""
    day = _choose(RECENT_SUM)[3]
    row = next(r for r in _rows() if r.column == "entry_day")
    stat = selectivity.from_row(row)
    entries = selectivity.ineq_const(stat, ">=", day.value.strip("'"), selectivity.TIME_KIND) * TABLE_ROWS
    seven_days = TABLE_ROWS * 7 / float(row.n_distinct)
    assert seven_days / 10 < entries < seven_days * 10
    assert entries < TABLE_ROWS / 20


# --- 时间戳范围:上下界 ---------------------------------------------------------

def test_join_range_bounds_differ_and_stay_inside_the_histogram():
    site, lower, upper, amt = _choose(JOIN_RANGE)
    hist = _hist("entry_day")
    lo, hi = lower.value.strip("'"), upper.value.strip("'")
    assert hist[0] <= lo < hi <= hist[-1]
    assert hi == hist[-1] and lo == "2026-12-02 00:00:00"
    assert site is None                          # 没有这一列的类型与统计:交回文本规则
    amts = _hist("amt")
    assert amt.value == amts[round(0.9 * (len(amts) - 1))]       # 数值列不加引号
    assert "90%" in amt.how


def test_between_gets_distinct_bounds():
    lower, upper = _choose("SELECT 1 FROM ledger.t_entry WHERE entry_day BETWEEN ? AND ?")
    assert lower.value < upper.value


def test_only_upper_bound_on_a_date_takes_the_median():
    (upper,) = _choose("SELECT 1 FROM ledger.t_entry WHERE entry_day < ?")
    hist = _hist("entry_day")
    assert upper.value.strip("'") == hist[len(hist) // 2] and "中位" in upper.how


def test_timezone_suffix_of_the_histogram_is_kept():
    sql = "SELECT 1 FROM ops.t_event WHERE happened_at >= ? AND happened_at < ?"
    hist = "{\"2026-11-01 00:00:00+08\",\"2026-11-20 00:00:00+08\",\"2026-12-08 12:00:00+08\"}"
    stats = samplevals.stats_index([_stat_row("t_event", "happened_at", hist)], sql)
    lower, upper = samplevals.choose(sql, ["timestamp with time zone"] * 2, stats, today=TODAY)
    assert (lower.value, upper.value) == ("'2026-12-01 12:00:00+08'", "'2026-12-08 12:00:00+08'")


# --- 真 date 列(B / PG 兼容库)的范围 -------------------------------------------

def test_date_column_range_keeps_date_only_literals():
    sql = "SELECT 1 FROM shop.t_order WHERE order_day >= ? AND order_day < ?"
    stats = samplevals.stats_index([_stat_row("t_order", "order_day", "{2026-01-01,2026-06-30,2026-12-07}")], sql)
    lower, upper = samplevals.choose(sql, ["date", "date"], stats, today=TODAY)
    assert (lower.value, upper.value) == ("'2026-11-30'", "'2026-12-07'")


def test_typed_literal_marks_a_time_slot_without_catalog_type():
    """`col >= TIMESTAMP ?`:类型关键字不是列名;没有列类型也没有统计时,按当前日期往前 7 天取。"""
    sql = "SELECT 1 FROM shop.t_order WHERE created >= TIMESTAMP ? AND created < TIMESTAMP ?"
    lower, upper = samplevals.choose(sql, [None, None], {}, today=TODAY)
    assert (lower.value, upper.value) == ("'2026-12-02 00:00:00'", "'2026-12-09 00:00:00'")


# --- 数值范围 ---------------------------------------------------------------------

def test_numeric_pair_takes_two_distinct_bounds_around_the_median():
    lower, upper = _choose("SELECT 1 FROM ledger.t_entry WHERE amt >= ? AND amt < ?")
    assert float(lower.value) < float(upper.value)
    assert lower.value in _hist("amt") and upper.value in _hist("amt")


def test_numeric_between_on_an_integer_column_is_bare_and_distinct():
    sql = "SELECT * FROM shop.t_item WHERE price BETWEEN ? AND ?"
    hist = "{" + ",".join(str(10 * i) for i in range(21)) + "}"
    stats = samplevals.stats_index([_stat_row("t_item", "price", hist)], sql)
    lower, upper = samplevals.choose(sql, ["integer", "integer"], stats, today=TODAY)
    assert (lower.value, upper.value) == ("90", "110")


def test_numeric_pair_on_a_lumpy_histogram_still_gets_distinct_bounds():
    sql = "SELECT * FROM shop.t_item WHERE price >= ? AND price <= ?"
    stats = samplevals.stats_index([_stat_row("t_item", "price", "{1,5,5,5,5,5,5,5,5,5,9}")], sql)
    lower, upper = samplevals.choose(sql, ["integer", "integer"], stats, today=TODAY)
    assert float(lower.value) < float(upper.value)


# --- IN 列表与等值 -----------------------------------------------------------------

def test_in_list_takes_successive_frequent_values():
    sql = "SELECT 1 FROM ledger.t_entry WHERE entry_kind IN (?, ?)"
    assert [h.value for h in _choose(sql)] == ["'K1'", "'K2'"]


def test_integer_in_list_values_are_bare():
    sql = "SELECT * FROM shop.t_order WHERE status IN (?, ?, ?) AND shop_id = ?"
    stats = samplevals.stats_index([_stat_row("t_order", "status", mcv="{3,1,2}", freqs="{.5,.3,.1}"),
                                    _stat_row("t_order", "shop_id", hist="{1,40,80,120}")], sql)
    hints = samplevals.choose(sql, ["smallint"] * 3 + ["integer"], stats, today=TODAY)
    assert [h.value for h in hints] == ["3", "1", "2", "80"]


def test_equality_on_a_time_column_without_stats_takes_today():
    (hint,) = samplevals.choose("SELECT 1 FROM ops.t_event WHERE happened_at = ?",
                                ["timestamp without time zone"], {}, today=TODAY)
    assert hint.value == "'2026-12-09 00:00:00'" and hint.source == "rule"


def test_alias_picks_the_right_table_when_a_column_is_in_both():
    sql = ("SELECT 1 FROM ledger.t_entry t JOIN ledger.t_holder a ON a.holder_no = t.holder_no "
           "WHERE a.holder_no = ?")
    other = _rows("t_holder", {"holder_no": {"most_common_vals": "{A1}", "most_common_freqs": "{.5}"}})
    stats = samplevals.stats_index(_rows() + other, sql)
    (hint,) = samplevals.choose(sql, ["character varying"], stats, today=TODAY)
    assert hint.value == "'A1'"


# --- 函数里的常量 -------------------------------------------------------------------

def test_function_constants_fallback_and_function_wrapped_columns():
    """nvl(max(x), ?) 的兜底参数取 0;upper(code) = ? 比较的不是裸列,不按统计取,交回文本规则。"""
    sql = "SELECT nvl(max(price), ?) FROM shop.t_item WHERE upper(code) = ? AND round(price, ?) > ?"
    fallback, code, digits, price = samplevals.choose(sql, [None] * 4, {}, today=TODAY)
    assert fallback.value == "0" and "兜底" in fallback.how
    assert code is None and digits is None and price is None


def test_coalesce_of_a_plain_column_is_not_treated_as_a_fallback():
    (hint,) = samplevals.choose("SELECT coalesce(nick, ?) FROM shop.t_user", [None], {}, today=TODAY)
    assert hint is None


# --- 没有列统计 / 不看列名 ------------------------------------------------------------

def test_no_stats_date_pair_uses_the_week_before_today():
    sql = "SELECT 1 FROM ledger.t_entry WHERE entry_day >= ? AND entry_day < ?"
    lower, upper = _choose(sql, stats={})
    assert (lower.value, upper.value) == ("'2026-12-02 00:00:00'", "'2026-12-09 00:00:00'")
    assert "没有列统计" in lower.how


def test_no_stats_numeric_pair_bounds_still_differ():
    lower, upper = _choose("SELECT 1 FROM ledger.t_entry WHERE amt >= ? AND amt < ?", stats={})
    assert float(lower.value) < float(upper.value)


def test_column_name_alone_does_not_decide_the_kind():
    """没有列类型、没有统计、也没有类型关键字时不按列名猜(created_date 照样交回文本规则)。"""
    sql = "SELECT 1 FROM shop.t_order WHERE created_date >= ? AND created_date < ?"
    assert samplevals.choose(sql, [None, None], {}, today=TODAY) == [None, None]


@pytest.mark.parametrize("sql", [
    "SELECT 1 FROM ledger.t_entry WHERE entry_kind LIKE ?",
    "SELECT 1 FROM ledger.t_entry WHERE entry_kind <> ?",
    "SELECT 1 FROM ledger.t_entry LIMIT ?",
    "SELECT 1 FROM ledger.t_entry WHERE amt + ? > 0",
])
def test_contexts_without_a_stats_rule_are_left_to_the_text_rules(sql):
    assert _choose(sql) == [None]
