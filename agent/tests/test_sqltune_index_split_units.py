"""索引扫描「三个数分开算」与普通聚合的复算。

计划形状:日期打头的 (entry_day, holder_no) 索引,Index Cond 是「日期范围 + 账号等值」,另带 Filter。
原先只拿最终输出行数(1 行)反推选择率,再当成要扫的索引项数和回表行数,复算 8.60、实测 17,324,634,
四种内核变体全报「对不上」—— 让人以为数据有问题。要扫多少索引项只取决于打头列的日期范围。

下面的统计信息、页数、行数取自一张 6 亿行大表的统计快照(fixtures/range_date_col_stats.json),
代价常数是出厂值。两份计划是同一条 SQL 的 EXPLAIN(日期取老的固定值 / 6 天前的日期)。
"""
import json
import pathlib
import sys
import types

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
# pytest 一个进程跑完全部测试:test_derivation_units 收集时把 calibrate / costmodel 从 sys.modules 清掉重载,
# 更早收集的 test_resolve_units 留下的 resolve 却还拿着旧 costmodel 的 ModelError —— 新 calibrate 接不住
# (单独跑全过、一起跑就挂)。只把 resolve 和它新依赖的两个模块清掉重载,让它跟着当前这份 costmodel 走;
# 不动 costmodel / calibrate 本身:test_derivation_units 里导入的 whatif 还拿着它们,动了 test_whatif_units 就挂。
for _m in ("aggcount", "indexquals", "resolve"):
    sys.modules.pop(_m, None)

import aggcount  # noqa: E402
import calibrate  # noqa: E402
import catalog  # noqa: E402
import costconst  # noqa: E402
import costmodel  # noqa: E402
import indexquals  # noqa: E402
import plantree  # noqa: E402
import resolve  # noqa: E402
import selectivity  # noqa: E402

COST = costconst.CostConstants(
    seq_page_cost=1.0, random_page_cost=4.0, cpu_tuple_cost=0.01,
    cpu_index_tuple_cost=0.005, cpu_operator_cost=0.0025, block_size=8192,
    effective_cache_size=1572864, work_mem=64 * 1024 * 1024, query_dop=1)

SQL = ("SELECT count(*), COALESCE(sum(amt), 0) FROM ledger.t_entry "
       "WHERE holder_no = $1 AND entry_kind = 'K1' AND entry_day >= $2")

_FIXTURE = json.loads((pathlib.Path(__file__).parent / "fixtures" / "range_date_col_stats.json")
                      .read_text(encoding="utf-8"))
_STATS = {r["attname"]: r for r in _FIXTURE["column_stats"]}
_HIST = _STATS["entry_day"]["histogram_bounds"]


def _col(column, n_distinct, correlation, mcv="", freqs="", hist=""):
    return types.SimpleNamespace(
        table="t_entry", column=column, n_distinct=n_distinct, null_frac=0.0,
        avg_width=8, correlation=correlation, most_common_vals=mcv,
        most_common_freqs=freqs, histogram_bounds=hist)


def _catalog():
    table = types.SimpleNamespace(
        schema="ledger", name="t_entry", pages=34078720, tuples=600000000,
        cur_pages=34078720, kind="r", size_mb=266240.0, planner_tuples=600000000.0)
    index = types.SimpleNamespace(
        table="t_entry", name="idx_entry_day_holder", is_unique=False,
        is_primary=False, pages=2831156, tuples=600000000,
        definition="CREATE INDEX idx_entry_day_holder ON ledger.t_entry "
                   "USING btree (entry_day, holder_no) TABLESPACE pg_default")
    columns = [
        _col("entry_day", 540.0, 0.989655, hist=_HIST),
        _col("holder_no", 13907673.0, 0.106452),
        _col("entry_kind", 8.0, 0.13, "{K1,K2,K3,K4,K5,K6,K7,K8}",
             "{.31,.29,.18,.08,.07,.04,.02,.01}"),
    ]
    return catalog.Catalog([table], [index], columns, [])


def _cond(date, holder="'1'::text"):
    date_rhs = date if date.startswith("$") else \
        "'%s'::timestamp(0) without time zone" % date
    return "((entry_day >= %s) AND ((holder_no)::text = %s))" % (date_rhs, holder)


def _plan(agg, scan, cond, filt="((entry_kind)::text = 'test'::text)", rows=1.0):
    node = {"Node Type": "Index Scan", "Parent Relationship": "Outer",
            "Scan Direction": "Forward", "Index Name": "idx_entry_day_holder",
            "Relation Name": "t_entry", "Alias": "t_entry",
            "Startup Cost": 0.0, "Total Cost": scan, "Plan Rows": rows,
            "Plan Width": 5, "Index Cond": cond}
    if filt:
        node["Filter"] = filt
    return plantree.parse([{"Plan": {
        "Node Type": "Aggregate", "Strategy": "Plain", "Startup Cost": agg[0],
        "Total Cost": agg[1], "Plan Rows": 1.0, "Plan Width": 40, "Plans": [node]}}])


SYNTHETIC = dict(agg=(17324634.46, 17324634.47), scan=17324634.45,
                 cond=_cond("2024-01-01 00:00:00"))
RECENT = dict(agg=(242552.52, 242552.53), scan=242552.51,
              cond=_cond("2026-12-02 00:00:00", "'A100200300'::text"),
              filt="((entry_kind)::text = 'K1'::text)")


def _calibrate(root, sql_text=SQL):
    cat = _catalog()
    return calibrate.calibrate_best_variant(
        root, lambda v: resolve.make_resolver(cat, COST, v, sql_text=sql_text))


def _scan_check(cal):
    return next(c for c in cal.checks if c.node_type == "Index Scan")


# --- 条件拆分 ----------------------------------------------------------------

def test_index_cond_is_split_into_column_operator_and_typed_literal():
    date, holder = indexquals.parse_conjuncts(SYNTHETIC["cond"])
    assert (date.column, date.op, date.rhs_kind, date.value) == \
        ("entry_day", ">=", "const", "2024-01-01 00:00:00")
    assert "timestamp" in date.cast
    assert (holder.column, holder.op, holder.rhs_kind, holder.value) == ("holder_no", "=", "const", "1")


@pytest.mark.parametrize("text,column,op,kind", [
    ("(t.id = $1)", "id", "=", "param"),
    ("(o.cust_id = c.id)", "cust_id", "=", "column"),
    ("(code IS NULL)", "code", "isnull", "other"),
    ("(name = ANY ('{a,b}'::text[]))", "name", "saop", "other"),
    ("(amt > 100.5)", "amt", ">", "const"),
])
def test_conjunct_shapes(text, column, op, kind):
    (clause,) = indexquals.parse_conjuncts(text)
    assert (clause.column, clause.op, clause.rhs_kind) == (column, op, kind)


def test_range_on_leading_column_ends_the_boundary():
    """btcostestimate:打头列不是等值就到此为止,后面列上的条件不缩小扫描范围。"""
    clauses = indexquals.parse_conjuncts(SYNTHETIC["cond"])
    bound = indexquals.boundary_quals(clauses, ["entry_day", "holder_no"])
    assert [c.column for c in bound] == ["entry_day"]


def test_equality_prefix_then_first_range_column_are_the_boundary():
    clauses = indexquals.parse_conjuncts("((a = 1) AND (b > 2) AND (b < 9) AND (c = 3))")
    bound = indexquals.boundary_quals(clauses, ["a", "b", "c"])
    assert [(c.column, c.op) for c in bound] == [("a", "="), ("b", ">"), ("b", "<")]


# --- 范围条件的选择率(直方图,时间戳按秒线性插值) -------------------------

def _date_stat():
    return selectivity.from_row(_col("entry_day", 540.0, 0.989655, hist=_HIST))


def test_timestamp_range_interpolates_within_the_bucket():
    """2026-12-02 落在 11-29..12-04 这一桶的 3/5 处:小于它的占 (98+0.6)/100,大于等于的 0.014。"""
    sel = selectivity.ineq_const(_date_stat(), ">=", "2026-12-02 00:00:00", selectivity.TIME_KIND)
    assert sel == pytest.approx(0.014)


def test_constant_below_the_histogram_selects_everything_with_ge():
    stat = _date_stat()
    assert selectivity.ineq_const(stat, ">=", "2024-01-01 00:00:00", selectivity.TIME_KIND) == 1.0
    assert not selectivity.endpoint_sensitive(stat, ">=", "2024-01-01 00:00:00", selectivity.TIME_KIND)


@pytest.mark.parametrize("op,value", [
    (">=", "2026-12-06 00:00:00"),      # 最后一桶里:规划器会拿索引里的实际最大值插值
    ("<", "2024-01-01 00:00:00"),       # 落在直方图外、几乎一行不选:结果全看实际端点
    (">", "2027-01-01 00:00:00"),
])
def test_endpoint_sensitive_constants_are_flagged(op, value):
    assert selectivity.endpoint_sensitive(_date_stat(), op, value, selectivity.TIME_KIND)


def test_text_range_is_refused_because_collation_decides_the_order():
    stat = selectivity.from_row(_col("holder_no", 100.0, 0.1, hist="{a,m,z}"))
    with pytest.raises(selectivity.SelectivityError):
        selectivity.ineq_const(stat, ">=", "k", "text")


# --- 普通聚合 ----------------------------------------------------------------

def test_aggregate_count_from_sql_text():
    assert aggcount.plain_aggregate_count(SQL) == (2, "")


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM t WHERE id IN (SELECT id FROM u)",
    "SELECT count(DISTINCT a) FROM t",
    "SELECT a, sum(b) FROM t GROUP BY a",
    "SELECT sum(b) OVER (ORDER BY a) FROM t",
    "SELECT sum(b) FROM t HAVING sum(b) > 1",
    "SELECT string_agg(a, ',' ORDER BY a) FROM t",
    "SELECT a FROM t",
])
def test_aggregate_count_refuses_what_the_formula_does_not_cover(sql):
    count, reason = aggcount.plain_aggregate_count(sql)
    assert count is None and reason


def test_plain_aggregate_formula():
    """startup = 子节点总代价 + 聚合个数 × cpu_operator_cost × 输入行数;total 再加一行 cpu_tuple_cost。"""
    est = costmodel.plain_aggregate(100.0, 1000.0, 2, COST)
    assert est.startup_cost == pytest.approx(105.0)
    assert est.total_cost == pytest.approx(105.01)
    assert sum(t.value for t in est.terms) == pytest.approx(est.total_cost)


# --- 代价模型:三个数分开 ---------------------------------------------------

def test_index_side_uses_boundary_selectivity_and_heap_side_charges_the_filter():
    """日期取老的固定值那份计划,逐项手算:

        索引读页        2831156 × 4                        = 11324624
        索引条目 CPU    6 亿 × (0.005 + 0.0025×2)          = 6000000
        btree 下降比较  ceil(log2(6e8))=30 × 0.0025        = 0.075
        索引层下降 CPU  (3+1) × 50 × 0.0025                = 0.5
        回表 IO         max 43×4=172,min 4+2=6,c²=0.97942  ≈ 9.4167
        回表每行 CPU    (0.01 + 0.0025×1) × 43             = 0.5375
    """
    inp = costmodel.IndexScanInput(
        index_pages=2831156.0, index_tuples=6e8, table_pages=34078720.0,
        table_tuples=6e8, selectivity=1.0 / 13907673.0, correlation=0.989655,
        total_table_pages=34078720.0, num_index_quals=2,
        boundary_selectivity=1.0, filter_operators=1)
    est = costmodel.index_scan(inp, COST)
    assert est.total_cost == pytest.approx(17324634.529, abs=0.01)
    assert sum(t.value for t in est.terms) == pytest.approx(est.total_cost)


# --- resolver + 校准闸:两份计划 --------------------------------------

@pytest.mark.parametrize("plan", [SYNTHETIC, RECENT], ids=["合成参数", "近6天"])
def test_chg1_plans_now_calibrate(plan):
    cal = _calibrate(_plan(**plan))
    assert cal.passed is True, cal.reason
    assert cal.coverage == 1.0
    scan = _scan_check(cal)
    assert scan.deviation < calibrate.DEFAULT_TOLERANCE
    assert scan.approximate is True
    notes = " ".join(scan.estimate.notes)
    assert "索引项" in notes and "打头列" in notes


def test_recent_plan_scans_seven_days_of_index_entries_not_one_row():
    """要扫 0.014 × 6 亿 = 840 万个索引项;回表和输出都只有 1 行。"""
    cal = _calibrate(_plan(**RECENT))
    entry_cpu = next(t for t in _scan_check(cal).estimate.terms if t.label == "索引条目 CPU")
    assert entry_cpu.value == pytest.approx(8400000 * 0.01)


def test_no_filter_but_trailing_equality_takes_heap_rows_from_plan_rows():
    """没有 Filter 时回表行数就是计划行数(实测,不估);索引项数照样按打头列范围算,不再反推。"""
    root = _plan(agg=(242552.60, 242552.61), scan=242552.59, cond=RECENT["cond"], filt="")
    cal = _calibrate(root)
    assert cal.passed is True, cal.reason
    assert _scan_check(cal).computed_total == pytest.approx(242552.585, abs=0.01)


def test_param_in_leading_range_is_unmodeled_not_a_mismatch():
    """最小改法:模型覆盖不了就判「未建模」,不报「四种内核版本变体都对不上」。"""
    root = _plan(agg=(17324634.46, 17324634.47), scan=17324634.45,
                 cond=_cond("$2", "$1"))
    cal = _calibrate(root, sql_text="")
    scan = _scan_check(cal)
    assert scan.status == calibrate.UNMODELED
    assert "打头列" in scan.reason and "范围" in scan.reason
    assert "四种" not in cal.reason
    assert "一个节点都没能复算" in cal.reason


def test_last_bucket_constant_is_unmodeled_because_planner_reads_actual_endpoint():
    root = _plan(agg=(1.0, 1.01), scan=1.0, cond=_cond("2026-12-06 00:00:00"))
    scan = _scan_check(_calibrate(root))
    assert scan.status == calibrate.UNMODELED
    assert "端点" in scan.reason


def test_estimated_output_rows_must_agree_with_plan_rows():
    """选择率估得跟规划器不一样时,复算对不上说明不了代价公式 —— 判未建模并说清是行数对不上。"""
    root = _plan(**dict(RECENT, rows=5000.0))
    scan = _scan_check(_calibrate(root))
    assert scan.status == calibrate.UNMODELED
    assert "输出行数" in scan.reason


def test_aggregate_without_sql_text_is_unmodeled_with_a_reason():
    cal = _calibrate(_plan(**SYNTHETIC), sql_text="")
    agg = next(c for c in cal.checks if c.node_type == "Aggregate")
    assert agg.status == calibrate.UNMODELED and "聚合" in agg.reason
    assert cal.passed is True and cal.coverage == 0.5


def test_hashed_aggregate_stays_unmodeled():
    node = plantree.parse([{"Plan": {
        "Node Type": "Aggregate", "Strategy": "Hashed", "Startup Cost": 1.0,
        "Total Cost": 2.0, "Plan Rows": 1.0, "Plan Width": 8}}])
    assert resolve.make_resolver(_catalog(), COST, sql_text=SQL)(node, [node]) is None


def test_equality_only_scan_without_filter_keeps_back_derivation():
    """Index Cond 全是边界条件、没有 Filter:三个数相等,照旧拿 Plan Rows 反推,与原先逐位相同。"""
    table = types.SimpleNamespace(schema="public", name="big", pages=1000, tuples=100000,
                                  cur_pages=1000, kind="r", size_mb=8.0, planner_tuples=100000.0)
    index = types.SimpleNamespace(table="big", name="big_a", is_unique=False, is_primary=False,
                                  pages=300, tuples=100000,
                                  definition="CREATE INDEX big_a ON big USING btree (a)")
    col = types.SimpleNamespace(table="big", column="a", n_distinct=1000.0, null_frac=0.0,
                                avg_width=4, correlation=0.5, most_common_vals="",
                                most_common_freqs="", histogram_bounds="")
    cat = catalog.Catalog([table], [index], [col], [])
    node = plantree.parse([{"Plan": {
        "Node Type": "Index Scan", "Index Name": "big_a", "Relation Name": "big",
        "Startup Cost": 0.0, "Total Cost": 1.0, "Plan Rows": 100.0, "Plan Width": 8,
        "Index Cond": "(a = 42)"}}])
    got = resolve.make_resolver(cat, COST)(node, [])
    expected = costmodel.index_scan(costmodel.IndexScanInput(
        index_pages=300.0, index_tuples=100000.0, table_pages=1000.0,
        table_tuples=100000.0, selectivity=0.001, correlation=0.5,
        total_table_pages=1000.0, num_index_quals=1), COST)
    assert got.total_cost == expected.total_cost
    assert got.notes == expected.notes
