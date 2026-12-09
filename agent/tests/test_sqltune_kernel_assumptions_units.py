"""sqltune 代价复算里三条原先标「待核实」的内核行为,按 openGauss 源码(openGauss-server 5e4da77)核对后的口径。

  1. 取索引实际端点(selfuncs.cpp: ineq_histogram_selectivity / get_actual_variable_range):
     二分查找碰到第一个或最后一个边界时去索引里取实际最小 / 最大值;直方图只有 2 个边界时两端一开始就都取。
     原先写成「边界不足 3 个时不去取」,对不上源码。
  2. cost_agg 的最终函数(costsize.cpp: cost_agg;clauses.cpp: count_agg_clauses_walker_isa):
     有最终函数的聚合每个一次性加 procost × cpu_operator_cost(内置函数 procost 都是 1,即 0.0025)。
     openGauss 的 sum(numeric)、count 没有最终函数(pg_aggregate.h),avg / stddev / variance 等有。
  3. date 按 timestamp(0)(gram.y: ConstDatetime 的 DATE_P):只有 A 兼容库把 date 列建成 timestamp(0);
     B / PG 兼容是真 date。插值口径两者相同:convert_to_scalar 把 date 换成同一个微秒刻度
     (date2timestamp_no_overflow)。
"""
import pathlib
import sys
import types

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import aggcount  # noqa: E402
import costconst  # noqa: E402
import costmodel  # noqa: E402
import indexquals  # noqa: E402
import selectivity  # noqa: E402

COST = costconst.CostConstants(
    seq_page_cost=1.0, random_page_cost=4.0, cpu_tuple_cost=0.01,
    cpu_index_tuple_cost=0.005, cpu_operator_cost=0.0025, block_size=8192,
    effective_cache_size=1572864, work_mem=64 * 1024 * 1024, query_dop=1)
RECENT_SUM = ("SELECT count(*), COALESCE(sum(amt), 0) FROM ledger.t_entry "
      "WHERE holder_no = $1 AND entry_kind = 'K1' AND entry_day >= $2")


def _stat(hist):
    return selectivity.from_row(types.SimpleNamespace(
        table="t", column="d", n_distinct=100.0, null_frac=0.0, correlation=0.9,
        most_common_vals="", most_common_freqs="", histogram_bounds=hist))


# --- 1. 实际端点 ---------------------------------------------------------------

def test_two_bound_histogram_fetches_both_actual_endpoints():
    """nvalues == 2 时两端都换成实际值(`if (nvalues == 2) have_end = get_actual_variable_range(..., &values[0], &values[1])`)。"""
    stat = _stat("{\"2026-01-01 00:00:00\",\"2026-12-01 00:00:00\"}")
    assert selectivity.endpoint_sensitive(stat, ">=", "2026-06-01 00:00:00", selectivity.TIME_KIND)
    assert selectivity.endpoint_sensitive(stat, "<", "2026-06-01 00:00:00", selectivity.TIME_KIND)


def test_middle_bucket_is_not_endpoint_sensitive():
    """常量落在中间的桶:插值只用到 values[i-1]、values[i],端点换不换都不影响结果。"""
    stat = _stat("{1,2,3,4,5}")
    assert not selectivity.endpoint_sensitive(stat, ">=", "3.5", selectivity.NUMBER_KIND)
    assert selectivity.endpoint_sensitive(stat, ">=", "4.5", selectivity.NUMBER_KIND)     # 最后一桶
    assert selectivity.endpoint_sensitive(stat, "<", "1.5", selectivity.NUMBER_KIND)      # 第一桶


# --- 2. 最终函数 ---------------------------------------------------------------

def test_count_and_sum_have_no_final_function():
    """count(*) 是 int8inc、sum(numeric) 是 numeric_add,openGauss 里两者都没有最终函数。"""
    assert aggcount.final_function_count(RECENT_SUM) == 0


@pytest.mark.parametrize("sql,expected", [
    ("SELECT avg(amt) FROM t", 1),
    ("SELECT count(*), avg(a), stddev(b), sum(c), variance(d) FROM t", 3),
    ("SELECT min(a), max(a), sum(a), count(a), bool_and(f) FROM t", 0),
    ("SELECT string_agg(a, ','), array_agg(a), median(a) FROM t", 3),
])
def test_final_functions_counted_per_aggregate(sql, expected):
    assert aggcount.final_function_count(sql) == expected


def test_plain_aggregate_charges_each_final_function_once():
    """startup = 子节点 + 转移函数 n × cpu_operator_cost × 行数 + 最终函数 k × cpu_operator_cost。"""
    est = costmodel.plain_aggregate(100.0, 1000.0, 2, COST, n_final=1)
    assert est.startup_cost == pytest.approx(105.0025)
    assert est.total_cost == pytest.approx(105.0125)
    assert sum(t.value for t in est.terms) == pytest.approx(est.total_cost)
    assert any("最终函数" in t.label for t in est.terms)


def test_plain_aggregate_without_final_function_has_no_extra_term():
    est = costmodel.plain_aggregate(100.0, 1000.0, 2, COST)
    assert est.total_cost == pytest.approx(105.01)
    assert not any("最终函数" in t.label for t in est.terms)
    assert not any("最终函数的一次性代价没算" in n for n in est.notes)


# --- 3. date 与 timestamp(0) ---------------------------------------------------

@pytest.mark.parametrize("cast", ["date", "timestamp(0) without time zone", "timestamp without time zone",
                                  "timestamp with time zone"])
def test_date_and_timestamps_share_the_time_scale(cast):
    assert indexquals.compare_kind(cast) == selectivity.TIME_KIND


def test_date_bounds_interpolate_on_the_same_scale_as_timestamps():
    """真 date 列的直方图边界只有日期;按同一个刻度插值,与 timestamp(0) 列得到同一个比例。"""
    as_date = _stat("{2026-12-01,2026-12-03,2026-12-05}")
    as_ts = _stat("{\"2026-12-01 00:00:00\",\"2026-12-03 00:00:00\",\"2026-12-05 00:00:00\"}")
    for stat in (as_date, as_ts):
        assert selectivity.ineq_const(stat, "<", "2026-12-02", selectivity.TIME_KIND) == pytest.approx(0.25)
