"""时段对比补的两样(common/triage/compare_more.py,1.6.1-r2)。

机制:diag.sql_baseline_compare 按增量排、基线里没有的语句排在最后再截前 N 条,窗口中途才出现的语句整条不进对比;
对比也不看时间模型。现在按 gaussdb-wdr / gaussdb-topsql 同一规则补列「基线窗口里没有」的语句(窗口内的量 = 终点 − 起点,
起点里没有按零算;两处取数都没截断才判;事务控制与运维语句不列),并对比两个窗口的解析 / 计划耗时占比。
"""
from common.triage import compare, compare_more

NEW = {"unique_sql_id": "5551", "query": "SELECT q.k FROM s5.t_quota q WHERE q.acct = $1", "calls": "900000",
       "total_sec": "7000.5", "avg_ms": "7.8", "cpu_sec": "6800.0"}
OLD = {"unique_sql_id": "5552", "query": "SELECT 1 FROM s5.t_old", "calls": "10", "total_sec": "9000", "avg_ms": "900"}
COMMIT = {"unique_sql_id": "5553", "query": "COMMIT", "calls": "5000000", "total_sec": "20000", "avg_ms": "0.4"}
VAC = {"unique_sql_id": "5554", "query": "VACUUM s5.t_old", "calls": "1", "total_sec": "8000", "avg_ms": "8000000"}
TINY = {"unique_sql_id": "5555", "query": "SELECT 2 FROM s5.t_x", "calls": "3", "total_sec": "1.0", "avg_ms": "333"}


def _time(db_s, parse_s):
    return [{"stat_name": "DB_TIME", "delta_us": str(int(db_s * 1e6))},
            {"stat_name": "PARSE_TIME", "delta_us": str(int(parse_s * 1e6))}]


def test_statements_absent_from_the_baseline_are_listed_with_their_window_amount():
    began = {**NEW, "calls": "100000", "total_sec": "1000.5", "cpu_sec": "800"}
    (item,) = compare_more.new_statements([COMMIT, VAC, NEW, OLD, TINY], [began, OLD], [OLD], cur_db_ms=20000.0 * 1000)
    assert (item["sql_id"], item["calls"], item["total_sec"], item["share_pct"], item["fresh"]) == ("5551", 800000, 6000.0,
                                                                                                    30.0, False)
    assert compare_more.new_sql_text(item).startswith(
        "sql_id=5551：〔基线窗口里没有〕这一窗口执行 800000 次、累计 6000.0 秒（CPU 6000 秒），占故障段数据库总耗时 30.0%；语句")


def test_a_statement_missing_at_the_window_start_counts_from_zero():
    (item,) = compare_more.new_statements([NEW], [], [], cur_db_ms=20000.0 * 1000)
    assert item["fresh"] and item["total_sec"] == 7000.5
    assert "故障窗口起点快照里还没有它，是窗口内新出现的" in compare_more.new_sql_text(item)


def test_no_judgement_when_a_probe_failed_or_was_truncated():
    wide = [{"unique_sql_id": str(n)} for n in range(compare_more.PROBE_WIDTH)]
    assert compare_more.new_statements([NEW], None, []) == ()
    assert compare_more.new_statements([NEW], [], None) == ()
    assert compare_more.new_statements([NEW], wide, []) == ()
    assert compare_more.new_statements([NEW], [], wide) == ()


def test_baseline_statements_and_already_compared_ones_are_not_listed():
    assert compare_more.new_statements([NEW], [], [NEW]) == ()
    assert compare_more.new_statements([NEW], [], [], listed=["5551"]) == ()


def test_parse_share_is_evidence_only_when_it_rose():
    cur, base = (300.0, 1000.0, 30.0), (5.0, 1000.0, 0.5)
    (item,) = compare_more.evidence((), cur, base)
    assert item.source == compare_more.PARSE_SOURCE and item.value == 30.0 and item.baseline == 0.5
    assert compare_more.evidence((), (60.0, 1000.0, 6.0), (40.0, 1000.0, 4.0)) == []
    assert compare_more.parse_line(cur, None) == ""


def test_compare_report_renders_new_statements_and_the_parse_line():
    report = compare.compute_compare(
        cur_window=(10, 11), base_window=(1, 2), cur_load_rows=(), base_load_rows=(), cur_wait_rows=(),
        base_wait_rows=(), sql_compare_rows=(), config_diff_rows=(), new_end_rows=[NEW, COMMIT],
        new_begin_rows=[], new_base_rows=[], cur_time_rows=_time(1000, 300), base_time_rows=_time(1000, 5))
    out = compare.render_compare_markdown(report)
    assert "- **Top SQL 窗口计时**：\n  - sql_id=5551：〔基线窗口里没有〕" in out and "5553" not in out
    assert "- 解析、重写、计划耗时：故障段 300.0 秒（占数据库总耗时 30.0%）vs 基线段 5.0 秒（0.5%）" in out
    assert {ev.source for ev in report.evidence} >= {compare_more.NEW_SOURCE, compare_more.PARSE_SOURCE}
    assert report.to_dict()["new_sqls"][0]["sql_id"] == "5551"


class Runner:
    def __init__(self):
        self.calls = []

    def run(self, name, values=None):
        self.calls.append((name, dict(values or {})))
        if name == compare_more.SNAP_SCRIPT:
            return [NEW] if values["snap"] == 11 else []
        if name == compare_more.TIME_SCRIPT:
            return _time(1000, 300 if values["e"] == 11 else 5)
        return []


def test_collect_compare_fetches_both_snapshot_ends_and_both_time_models():
    runner = Runner()
    report = compare.collect_compare(runner, cur_begin=10, cur_end=11, base_begin=1, base_end=2)
    asked = {(n, tuple(sorted(v.items()))) for n, v in runner.calls}
    assert (compare_more.SNAP_SCRIPT, (("limit", compare_more.END_TOP), ("snap", 11))) in asked
    assert (compare_more.SNAP_SCRIPT, (("limit", compare_more.PROBE_WIDTH), ("snap", 10))) in asked
    assert (compare_more.SNAP_SCRIPT, (("limit", compare_more.PROBE_WIDTH), ("snap", 2))) in asked
    assert report.new_sqls[0]["sql_id"] == "5551" and report.parse_cur[2] == 30.0 and report.parse_base[2] == 0.5


def test_wait_times_are_labeled_on_both_sides():
    def series(first, last):
        return [dict(snapshot_id=first, wait_type="Lock", total_wait_us=0),
                dict(snapshot_id=first + 1, wait_type="Lock", total_wait_us=last * 1000)]

    report = compare.compute_compare(cur_window=(4, 5), base_window=(1, 2), cur_load_rows=[], base_load_rows=[],
                                     cur_wait_rows=series(4, 45000), base_wait_rows=series(1, 5000),
                                     sql_compare_rows=[], config_diff_rows=[])
    text = compare.render_compare_markdown(report)
    assert "5000.0ms" in text and "45000.0ms" in text and "+40000.0ms" in text
