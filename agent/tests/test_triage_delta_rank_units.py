"""窗口对比(增量)清单的排序口径:按增量排;只有这次问的就是 CPU 时才按窗口内 CPU 排。

画像全开(L0 / L1,或推不出现象时退回全开)只是「宁可多采」把 CPU 那一路采集顺带打开,不等于问 CPU:
这时窗口对比要按耗时增量排,否则增量接近 0、CPU 很大的常驻大语句会把真正变慢的语句挤出前 3。
累计榜(没有对比窗口时按 CPU 时间排的 CPU 热点榜)不受影响。
"""
import pytest

from common.inspect.profile import Profile
from common.triage import pack, switches as tsw
from common.triage.sql_delta import analyze_sql_deltas

BIG = [("3780251196", 4868687.6, 4868591.9, 3175231.0), ("1409129564", 3600182.7, 3600124.4, 2820895.9),
       ("3418865390", 4672829.0, 4672729.3, 2548815.8)]
SLOWER = ("3058812746", 6048530.6, 3446000.0, 1693004.9)       # 单次 38 → 160 ms,调用次数不变


def _row(sid, cur_ms, base_ms, cpu_ms, calls=37863):
    return {"sql_id": sid, "cur_calls": calls, "base_calls": calls, "cur_db_ms": cur_ms, "base_db_ms": base_ms,
            "cur_cpu_ms": cpu_ms, "cur_io_ms": 1000.0, "query_sample": "select %s from app.t" % sid}


ROWS = [_row(*r) for r in (*BIG, SLOWER)]


def test_window_comparison_can_rank_by_increment_while_the_cumulative_board_stays_by_cpu():
    items = analyze_sql_deltas(ROWS, (), (), by_cpu=True, window_by_cpu=False)
    assert items[0].sql_id == SLOWER[0] and items[0].cpu_ms is None
    assert [i.sql_id for i in analyze_sql_deltas(ROWS, (), (), by_cpu=True)][0] == BIG[0][0]   # 缺省照旧
    cumulative = [{"unique_sql_id": "1", "calls": 10, "avg_ms": 1, "total_sec": 900.0, "cpu_sec": 10.0, "io_sec": 1},
                  {"unique_sql_id": "2", "calls": 10, "avg_ms": 1, "total_sec": 100.0, "cpu_sec": 90.0, "io_sec": 1}]
    ranked = analyze_sql_deltas((), (), cumulative, by_cpu=True, window_by_cpu=False)
    assert [i.sql_id for i in ranked] == ["2", "1"] and ranked[0].cpu_ms == 90000.0


@pytest.mark.parametrize("topics, text, expected", [
    (tsw.ALL_TOPICS, "", False),                                  # 画像全开:CPU 是顺带开的
    (frozenset({tsw.TOPIC_CPU}), "", True),                       # 告警是 CPU:画像只开了 CPU 这几路
    (frozenset({tsw.TOPIC_CPU, tsw.TOPIC_SLOW, tsw.TOPIC_STATS}), "", True),
    (frozenset({tsw.TOPIC_LOCK}), "", False),
    (None, "CPU 使用率一直 90% 以上", True),                       # runtime:原话点名 CPU
    (None, "业务都在变慢，帮我看看数据库怎么了", False),
])
def test_cpu_asked_only_when_cpu_is_the_question(topics, text, expected):
    assert tsw.cpu_asked(topics, tsw.resolve(text, topics)) is expected


class Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, _values=None):
        return self.rows.get(name, [])


def _triage(tmp_path, profile, query=""):
    runner = Runner({"diag.sql_baseline_compare": ROWS})
    return pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "missing", detail_dir=tmp_path,
                               begin_snap=9218, end_snap=9222, base_begin_snap=9214, base_end_snap=9218,
                               profile=profile)


def _delta_ids(result):
    return [ev.objects[0] for ev in result.evidence if ev.source == "triage.sql_delta"]


def test_all_on_inspection_lists_the_largest_increment_first(tmp_path):
    profile = Profile("L1", True, tsw.ALL_TOPICS, (), "L1:上下文不足,首诊各路采集全开")
    result = _triage(tmp_path, profile, "参数变更后例行巡检")
    assert _delta_ids(result)[0] == SLOWER[0]
    assert result.sql_deltas[0].sql_id == SLOWER[0]
    first = next(ev for ev in result.evidence if ev.source == "triage.sql_delta")
    assert "累计增加 2602530.6 ms" in first.summary and "故障窗口内 CPU" not in first.summary


def test_cpu_alert_inspection_still_ranks_the_window_by_cpu(tmp_path):
    profile = Profile("L2", False, frozenset({tsw.TOPIC_CPU}), ("CPU 使用率",), "L2:只开相关几路采集")
    result = _triage(tmp_path, profile, "告警：CPU使用率过高")
    assert _delta_ids(result)[0] == BIG[0][0]
    first = next(ev for ev in result.evidence if ev.source == "triage.sql_delta")
    assert "故障窗口内 CPU 3175231.0 ms" in first.summary
