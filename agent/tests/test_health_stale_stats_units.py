"""统计新鲜度:采集器一侧(假 runner,不连库)。SQL 形态见 test_health_registry_units.py。

faultlab V7(2026-10-24):导入 50 万行没做 ANALYZE 的 fl.import_stage 根本不在候选里。
候选门槛加了「实时页数」(min_pages),采集器要把它传下去;旧白名单没有这个参数时
中间件会拒,以前那条路径静默当成「没有陈旧的表」。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("collectors", "model", "thresholds", "util", "report", "aggregate", "counters",
           "running_sql", "statsnote"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors  # noqa: E402
import model  # noqa: E402
import thresholds  # noqa: E402
from common import access  # noqa: E402


class _Runner:
    def __init__(self, stale):
        self.stale, self.calls = stale, []

    def run(self, script, params=None):
        self.calls.append((script, dict(params or {})))
        if script == "health.stale_stats":
            if isinstance(self.stale, Exception):
                raise self.stale
            return self.stale
        if script == "health.invalid_index":
            return [{"cnt": "0"}]
        return []


def _never_analyzed():
    return {"tbl_name": "fl.import_stage", "frozen_pages": "0", "cur_pages": "4202", "frozen_tuples": "0",
            "live_tuples": "0", "stat_columns": "0", "last_analyze": "never", "last_autoanalyze": "never"}


def test_collector_passes_the_page_gate():
    th = thresholds.default_thresholds()
    r = _Runner([])
    collectors.collect_schema(r, th, 10)
    params = dict(r.calls)["health.stale_stats"]
    assert params["min_pages"] == th.stale_min_pages == 128
    assert params["min_rows"] == th.stale_min_rows


def test_a_never_analyzed_table_is_flagged():
    """V7 形态:relpages=0、reltuples=0、pg_stats 0 列 —— 判定本来就会报,缺的只是它进不了候选。"""
    d = collectors.collect_schema(_Runner([_never_analyzed()]), thresholds.default_thresholds(), 10)
    assert [f.code for f in d.findings] == ["STALE_STATS"]
    assert "fl.import_stage" in d.findings[0].metric


def test_an_unreadable_stale_stats_script_is_said_not_silent():
    """行方还没重导白名单时,新代码传的 min_pages 会被中间件拒(脚本未声明的参数)。"""
    err = access.QueryError("传入了脚本未声明的参数：min_pages")
    d = collectors.collect_schema(_Runner(err), thresholds.default_thresholds(), 10)
    rows = [r for r in d.rows if r[0] == "统计新鲜度"]
    assert rows and rows[0][1] == "（取不到）" and "min_pages" in rows[0][2]
    assert d.findings == []
    assert "统计不足以支撑估算的表 取不到" in d.headline, "取不到就不能写成 0 张"


# ---------------------------------------------------------------- 上次 ANALYZE:手工与自动都给(v1.6.1 r2)

def _fresh(**over):
    row = {"tbl_name": "s.big", "frozen_pages": "1000", "cur_pages": "1000", "frozen_tuples": "50000",
           "live_tuples": "50000", "stat_columns": "6", "last_analyze": "never",
           "last_autoanalyze": "2026-12-01 03:00:00"}
    row.update(over)
    return row


def _freshness_cell(row):
    d = collectors.collect_schema(_Runner([row]), thresholds.default_thresholds(), 10)
    return next(r[2] for r in d.rows if r[0] == "统计新鲜度" and r[1] == row["tbl_name"])


def test_auto_analyze_time_is_shown_next_to_the_manual_one():
    """只取手工的 last_analyze 时,靠自动收集的大表全显示 never,读起来像从没收集过统计。"""
    cell = _freshness_cell(_fresh())
    assert "上次 ANALYZE 手工 never、自动 2026-12-01 03:00:00" in cell


def test_old_whitelist_without_the_auto_column_says_so():
    row = _fresh()
    del row["last_autoanalyze"]
    assert "上次 ANALYZE 手工 never（自动收集的时刻本次取不到）" in _freshness_cell(row)


def test_the_stale_finding_evidence_carries_both_times():
    row = _fresh(stat_columns="0", tbl_name="s.empty")
    d = collectors.collect_schema(_Runner([row]), thresholds.default_thresholds(), 10)
    f = next(f for f in d.findings if f.code == "STALE_STATS")
    assert "上次 ANALYZE 手工 never、自动 2026-12-01 03:00:00 仅供参考" in f.evidence


# ---------------------------------------------------------------- 统计被记成 0 行(v1.6.1 r2)

def _zero_rows(frozen="0", live="21000000", frozen_pages="1000", cur_pages="260000", stat_columns="6"):
    """ANALYZE 时数据还没提交:pg_stats 有列、reltuples=0,实际两千多万行。"""
    return {"tbl_name": "app.big_fact", "frozen_pages": frozen_pages, "cur_pages": cur_pages,
            "frozen_tuples": frozen, "live_tuples": live, "stat_columns": stat_columns,
            "last_analyze": "never", "last_autoanalyze": "2026-12-08 09:00:00"}


def test_zero_statistic_rows_lead_the_title_not_the_page_drift():
    d = collectors.collect_schema(_Runner([_zero_rows()]), thresholds.default_thresholds(), 10)
    f = d.findings[0]
    assert f.code == "STALE_STATS"
    assert f.value.startswith("统计行数 0、实际约 21000000 行（优化器会按约 1 行估）")
    assert "ANALYZE 时数据尚未可见（装载未提交，或表被清空后重装）" in f.value
    assert "长大了" not in f.value.replace("不是「之后长大了」", ""), "不再说成表在之后长大了"
    assert f.value.index("统计行数") < f.value.index("页数作补充"), "页数偏离留在后面作补充"


def test_far_fewer_statistic_rows_also_lead_the_title():
    d = collectors.collect_schema(_Runner([_zero_rows(frozen="1000", live="2000000")]),
                                  thresholds.default_thresholds(), 10)
    assert d.findings[0].value.startswith("统计行数 1000、实际约 2000000 行（优化器按 1000 行估，少估约 2000 倍）")


def test_rows_close_to_the_statistics_keep_the_page_drift_title():
    d = collectors.collect_schema(_Runner([_zero_rows(frozen="900000", live="1000000")]),
                                  thresholds.default_thresholds(), 10)
    assert d.findings[0].value.startswith("冻结页数 1000 与实时页数 260000 相差")


def test_a_small_table_with_zero_rows_is_not_lead_by_rows():
    """实时行数没过 stale_min_rows 的表不按行数开头(小表按 1 行估无所谓)。"""
    th = thresholds.default_thresholds()
    small = _zero_rows(live=str(th.stale_min_rows - 1))
    d = collectors.collect_schema(_Runner([small]), th, 10)
    assert not d.findings[0].value.startswith("统计行数")


def test_never_analyzed_tables_keep_their_own_reason():
    d = collectors.collect_schema(_Runner([_zero_rows(stat_columns="0")]), thresholds.default_thresholds(), 10)
    assert d.findings[0].value.startswith("pg_stats 里一列统计信息都没有")


def test_zero_statistic_rows_on_a_big_table_is_a_warning():
    """计划按空表估的那一档升到 WARN:固定 NOTICE 时 record 回显按严重度只列前几条,这条会被挤到「其余」里。"""
    d = collectors.collect_schema(_Runner([_zero_rows()]), thresholds.default_thresholds(), 10)
    assert d.findings[0].severity == model.Severity.WARN


def test_other_stale_cases_stay_a_notice():
    th = thresholds.default_thresholds()
    for row in (_zero_rows(frozen="1000", live="2000000"),            # 远少于实际,但不是 0
                _zero_rows(frozen="900000", live="1000000"),           # 只有页偏离
                _zero_rows(stat_columns="0"),                          # 从没 ANALYZE 过
                _zero_rows(live=str(th.stale_min_rows - 1))):          # 小表
        d = collectors.collect_schema(_Runner([row]), th, 10)
        assert d.findings[0].severity == model.Severity.NOTICE, row
