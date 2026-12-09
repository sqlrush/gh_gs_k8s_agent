"""没有对比窗口时,累计榜第一只作背景,不作已证实的实测。

机制:累计榜是自统计重置以来的总量,既不对应所问时段,也不对应此刻;它若以已证实实测进台账,摘要证据行、
db_normal 关键指标、potential 骨架都会引它,模型就把「累计第一」写成了原因(回放里实时模式、窗口模式都出现过)。
按总耗时排、按 CPU 时间排(问 CPU 时)两支一样处理。db_normal 的关键指标改用此刻 / 所问时段的已证实实测,
一条都没有时不下「数据库侧正常」的结论,改交 inconclusive 写明缺口,不拿累计值充数。
"""
import types
from dataclasses import replace

import pytest

from common.evidence import from_triage_pack
from common.evidence.ledger import EvidenceItem
from common.evidence.submission import prepare_submission
from common.triage import normal_metrics, pack, summary
from common.triage.sql_delta import SqlDeltaItem

NO_RATE = types.SimpleNamespace(current_db_ms_per_s=None, baseline_db_ms_per_s=None)
QUIET = "接口要等几秒，帮我看看数据库"      # 此刻无异常:首诊判 STOP_DB_NORMAL


def _cumulative(**kw):
    base = dict(sql_id="1001", query_sample="select 1 from app.t", user_name="app", cur_calls=900, base_calls=None,
                cur_db_ms=1800.0, base_db_ms=None, delta_db_ms=None, cur_avg_ms=2.0, base_avg_ms=None,
                calls_ratio=None, avg_time_ratio=None, driver="stable", delta_share_pct=61.0, is_new_sql=None)
    return SqlDeltaItem(**{**base, **kw})


def _evidence(sqls, window):
    items = []
    add = lambda source, category, summary, **kw: items.append(  # noqa: E731
        pack.TriageEvidence(id="E%d" % (len(items) + 1), source=source, category=category, summary=summary, **kw))
    pack._add_sql_and_change_evidence(add, NO_RATE, sqls, None, window=window)
    return [ev for ev in items if ev.source == "triage.top_sql"]


@pytest.mark.parametrize("window, note", [(True, pack.WINDOW_CUMULATIVE_NOTE), (False, pack.NOW_CUMULATIVE_NOTE)])
@pytest.mark.parametrize("extra, metric", [({}, "sql_total_ms"),
                                           ({"cpu_ms": 30210.4, "io_ms": 512.0}, "sql_total_cpu_ms")])
def test_cumulative_leader_is_background_in_both_modes(window, note, extra, metric):
    top, = _evidence([_cumulative(**extra)], window=window)
    assert top.metric == metric and top.objects == ("1001",)
    assert not top.confirmed and top.summary.endswith("没有对比窗口" + note)


def test_window_comparison_stays_measured():
    items = []
    add = lambda source, category, summary, **kw: items.append((source, kw.get("confirmed", True)))  # noqa: E731
    grown = _cumulative(base_calls=800, base_db_ms=900.0, delta_db_ms=900.0, base_avg_ms=1.1, driver="per_call_slower")
    pack._add_sql_and_change_evidence(add, NO_RATE, [grown], None, window=True)
    assert items == [("triage.sql_delta", True)]


class _Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, _values=None):
        return self.rows.get(name, [])


def _quiet_pack(tmp_path):
    rows = {"topsql.top_sql": [dict(unique_sql_id="42", calls=1, avg_ms=20, total_sec=.02, query="select * from app.t")]}
    return pack.collect_triage(_Runner(rows), query_text=QUIET, kb_dir=tmp_path / "missing", detail_dir=tmp_path / "d")


def test_db_normal_template_uses_current_measurements_not_the_cumulative_ranking(tmp_path):
    result = _quiet_pack(tmp_path)
    assert result.stop_decision.code == "STOP_DB_NORMAL"
    top = next(ev for ev in result.evidence if ev.source == "triage.top_sql")
    metrics = summary.build_judgment_template(result)["db_normal"]["key_metrics"]
    assert metrics and top.summary not in metrics and all("活跃会话" in m for m in metrics)
    sub = prepare_submission(from_triage_pack(result, query_text=QUIET), {"status": "db_normal"})
    assert sub.result.ok and top.summary not in sub.judgment.db_normal.key_metrics


def _item(eid, source, summary_text, confirmed=True):
    return EvidenceItem(id=eid, source=source, kind="measured", category="x", summary=summary_text, confirmed=confirmed)


def test_without_any_current_measurement_the_gap_is_stated():
    items = (_item("E1", "triage.top_sql", "语句 42 在榜内累计耗时 20.0 ms；没有对比窗口", confirmed=False),
             _item("E2", "triage.changes", "近 24 小时：DDL 1 项"),
             _item("E3", "triage.window_memory", "动态内存峰值 dynamic_peak_memory 32739 MB"))   # 启动以来的峰值,不对应所问时段
    assert normal_metrics.current(items) == () and normal_metrics.key_metrics(items) == (normal_metrics.MISSING,)
    now = _item("E4", "triage.time_model", "本次前台采样：活跃会话 3 个，等锁会话 0 个")
    window = _item("E5", "triage.window_active", "所问时段 09:41–10:01 每分钟平均活跃会话最高 40.0")
    assert normal_metrics.key_metrics((*items, now, window)) == (now.summary, window.summary)


def test_db_normal_without_any_current_measurement_becomes_inconclusive(tmp_path):
    result = _quiet_pack(tmp_path)
    bare = replace(result, evidence=tuple(ev for ev in result.evidence if ev.source != "triage.time_model"))
    tpl = summary.build_judgment_template(bare)
    assert tpl["status"] == "inconclusive" and tpl["inconclusive"]["missing_evidence"] == normal_metrics.MISSING
    sub = prepare_submission(from_triage_pack(bare, query_text=QUIET), tpl)
    assert sub.result.ok and sub.judgment.status == "inconclusive"
    assert sub.judgment.inconclusive.missing_evidence == normal_metrics.MISSING


def test_the_stated_gap_survives_the_evidence_corrections(tmp_path):
    result = _quiet_pack(tmp_path)
    ledger = from_triage_pack(result, query_text=QUIET)
    judgment = {"status": "db_normal", "db_normal": {"summary": "", "key_metrics": [normal_metrics.MISSING]}}
    sub = prepare_submission(ledger, judgment)
    assert sub.result.ok and sub.judgment.db_normal.key_metrics == (normal_metrics.MISSING,)
