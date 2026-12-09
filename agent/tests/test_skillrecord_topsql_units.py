"""技能实测转台账条目 · topsql(common/skillrecord/topsql.py)。

钉住三种 --format json 的形状:
- 累计榜(不带 --window):stdout 是行列表,口径是「实例统计重置以来的累计」,输出里没有取数时刻,ts 留空不编;
- 现场采样 / 距上次(--live-sample / --since-last):stdout 也是行列表(行带 is_new / self_sec),
  输出里没有采样时刻与时长,ts 留空;
- 时段(--window / --from):dict,口径是评估时段(window.begin_ts – end_ts),ts 取终点,所问时段与实际评估的
  不一致时写明;端点受限(窗口增量未知)的 SQL 只记末端累计读数,写明不是窗口内增量。
数字原样(avg_ms 不取整),对象是 sql_id,连接名(带地址)不进台账。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402
from common.evidence.ledger import EvidenceItem  # noqa: E402

ALL = [skillrecord.ALL_DIMS]   # 这里钉的是每格怎么转,连逐行明细一起要

SKILL = "gaussdb-topsql"

CUMULATIVE = [
    {"sql_id": "1001", "query": "SELECT a FROM s1.t1 WHERE k = $1", "calls": 12059, "total_sec": 7863117.24,
     "avg_ms": 652053.84, "rows": 34973983, "cpu_sec": 542694.19, "io_sec": 7320423.05, "rows_written": 0,
     "user": "u_rpt", "plan_hint": "", "plan_hint_text": ""},
    {"sql_id": "1002", "query": "UPDATE s1.t2 SET v = $1", "calls": 30, "total_sec": 1.5, "avg_ms": 50.0,
     "rows": 30, "cpu_sec": None, "io_sec": 0.2, "rows_written": 30, "user": "u_app",
     "plan_hint": "sqltune", "plan_hint_text": "取计划请走 SQL 调优"},
]

DELTA = [
    {"sql_id": "2001", "query": "SELECT count(*) FROM s1.t1 WHERE k = $1", "calls": 423, "total_sec": 553.815266,
     "avg_ms": 1309.2559479905435, "rows": 423, "is_new": True, "self_sec": 521.727801, "cpu_sec": 520.840006,
     "plan_hint": "", "plan_hint_text": ""},
    {"sql_id": "2002", "query": "SELECT v FROM s1.t2", "window_status": "end_only", "end_calls": 99,
     "end_total_sec": 12.5, "end_rows": 990, "paired_participants": 0, "paired_calls": None,
     "paired_total_sec": None, "plan_hint": "", "plan_hint_text": ""},
]

SPAN = {
    "conn": "api/10-0-0-9-db", "by": "cpu", "limit": 10, "mode": "span",
    "want_from": "2026-03-01 10:48:00", "want_to": "2026-03-01 10:53:00",
    "eval_from": "2026-03-01 10:47:57", "eval_to": "2026-03-01 10:53:02", "complete": False,
    "span_note": "实际评估的是 快照 1（03-01 10:47） → 此刻（03-01 10:53:02）",
    "window_warning": "窗口退回到最近的快照", "window": {"begin_ts": "2026-03-01 10:47:57", "end_ts": "2026-03-01 10:53:02"},
    "window_s": 305, "reset": False,
    "system_sql": {"excluded": ["3009"], "excluded_seconds": 1934.874, "note": "另有 1 条系统 SQL 未列入(合计 1935 秒)。"},
    "rows": [{"sql_id": "3001", "query": "SELECT x FROM s1.t3", "calls": 13, "total_sec": 8473.0,
              "avg_ms": 651769.2307692308, "rows": 37700, "is_new": False, "self_sec": 8473.0, "cpu_sec": 584.637,
              "plan_hint": "", "plan_hint_text": ""}],
    "endpoint_observations": [{"sql_id": "3002", "query": "SELECT y FROM s1.t4", "window_status": "participants_changed",
                               "end_calls": 7, "end_total_sec": 3.25, "end_rows": 70, "paired_participants": 1,
                               "paired_calls": 2, "paired_total_sec": 0.5, "plan_hint": "", "plan_hint_text": ""}],
}


def _by(items, metric, obj):
    out = [i for i in items if i["metric"] == metric and obj in i["objects"]]
    assert out, (metric, obj)
    return out[0]


def _common_checks(items):
    assert items
    for i in items:
        assert i["objects"] and i["metric"] and i["scope"], i
        assert str(i["value"]) in i["summary"] and i["scope"] in i["summary"], i
        assert i["kind"] == "measured"
        assert "10-0-0-9" not in str(i)


def test_cumulative_rows_are_verbatim_since_reset():
    items = skillrecord.convert(SKILL, CUMULATIVE, dims=ALL)
    _common_checks(items)
    total = _by(items, "total_sec", "1001")
    assert total["value"] == 7863117.24 and total["objects"] == ["1001"] and total["ts"] == ""
    assert total["scope"].startswith("累计") and "u_rpt" in total["summary"] and "SELECT a FROM s1.t1" in total["summary"]
    assert total["source"] == "gaussdb-topsql cumulative" and total["category"] == "Top SQL（累计）"
    # 累计榜只作背景(首诊同一条底线):一律未确证,口径写明不对应所问时段 / 此刻
    assert all(i["confirmed"] is False for i in items)
    assert "自统计重置以来的累计值" in total["scope"] and "不对应所问时段" in total["scope"] and "只作背景" in total["scope"]
    assert EvidenceItem.from_dict(dict(total, id="E1")).confirmed is False              # 进台账后仍是未确证
    assert _by(items, "avg_ms", "1001")["value"] == 652053.84
    assert _by(items, "rows_written", "1002")["value"] == 30
    assert not [i for i in items if i["metric"] == "cpu_sec" and "1002" in i["objects"]]    # 空值不记成 0
    assert not [i for i in items if i["metric"] in ("plan_hint", "plan_hint_text", "user", "query")]


def test_live_sample_rows_and_endpoint_observations():
    items = skillrecord.convert(SKILL, DELTA, dims=ALL)
    _common_checks(items)
    avg = _by(items, "avg_ms", "2001")
    assert avg["value"] == 1309.2559479905435 and avg["ts"] == "" and avg["category"] == "Top SQL（增量）"
    assert "新出现" in avg["summary"] and avg["source"] == "gaussdb-topsql delta"
    assert all(i.get("confirmed", True) is True for i in items)            # 增量不受累计榜那条底线影响
    assert _by(items, "self_sec", "2001")["value"] == 521.727801
    end = _by(items, "end_calls", "2002")
    assert end["value"] == 99 and "不是窗口内增量" in end["summary"] and "end_only" in end["summary"]
    assert end["category"] == "Top SQL（窗口增量未知）"
    assert not [i for i in items if i["metric"] in ("paired_calls", "paired_total_sec") and "2002" in i["objects"]]


def test_span_uses_the_evaluated_window():
    items = skillrecord.convert(SKILL, SPAN, dims=ALL)
    _common_checks(items)
    cpu = _by(items, "cpu_sec", "3001")
    assert cpu["value"] == 584.637 and cpu["ts"] == "2026-03-01 10:53:02"
    assert "2026-03-01 10:47:57 – 2026-03-01 10:53:02" in cpu["scope"]
    assert "所问 2026-03-01 10:48:00 – 2026-03-01 10:53:00" in cpu["scope"] and "未完全覆盖" in cpu["scope"]
    assert cpu["source"] == "gaussdb-topsql span --by cpu" and cpu["category"] == "Top SQL（时段增量）"
    assert all(i.get("confirmed", True) is True for i in items)
    end = _by(items, "end_total_sec", "3002")
    assert end["value"] == 3.25 and end["ts"] == "2026-03-01 10:53:02" and "不是窗口内增量" in end["summary"]
    paired = _by(items, "paired_calls", "3002")
    assert paired["value"] == 2 and paired["ts"] == "2026-03-01 10:53:02"
    sys_sql = _by(items, "未列入的系统 SQL 合计耗时(s)", "3009")
    assert sys_sql["value"] == 1934.874
    note = next(i for i in items if i["metric"] == "口径")
    assert note["value"] == SPAN["span_note"] and note["objects"] == ["实例"]
    warn = next(i for i in items if i["metric"] == "窗口提示")
    assert warn["value"] == "窗口退回到最近的快照"


def test_empty_list_is_recorded_not_dropped():
    items = skillrecord.convert(SKILL, [])
    assert len(items) == 1 and items[0]["metric"] == "榜单" and items[0]["value"] == "空"
    assert items[0]["confirmed"] is False             # 口径无从分辨(可能是累计榜),同累计榜只作背景


@pytest.mark.parametrize("bad", ["text", 3, [1, 2], {"mode": "cumulative"}, {"mode": "span"}])
def test_topsql_rejects_other_shapes(bad):
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert(SKILL, bad)
