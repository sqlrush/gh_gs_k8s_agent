"""WDR Top SQL:起点快照里没有、窗口内才出现的语句按起点为零计入排行。

评测试跑发现:这类语句原来只记成「缺少完整窗口耗时」,不参与排行,窗口中途上线的一批语句整体掉出 Top SQL。
规则与 gaussdb-topsql 的 delta.py 一致:起点取数没截断(返回行数不到取数宽度)才按起点为零算,截断了仍按缺起点。
本文件的数值都是虚构的。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "wdr_newsql"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C                                   # noqa: E402
import thresholds                                        # noqa: E402
import wdr_newsql as N                                   # noqa: E402
from common import access                                # noqa: E402
from model import Options                                # noqa: E402

BEGIN, END = 300, 301


def stmt(sid, elapsed_s, calls=10, query="select * from t_demo where k = ?"):
    return {"window_status": "measured", "sid": sid, "query": query, "calls": str(calls),
            "elapsed_us": str(int(elapsed_s * 1e6)), "cpu_us": str(int(elapsed_s * 5e5)), "spill_kb": "0",
            "phys_blocks": "7"}


def gap(sid, end_s, status="end_only", query="insert into t_demo_log values (?)"):
    return {"window_status": status, "sid": sid, "query": query, "calls": "", "elapsed_us": "", "cpu_us": "",
            "spill_kb": "", "phys_blocks": "", "end_elapsed_us": str(int(end_s * 1e6))}


def snap(sid, total_s, calls=1, cpu_s=None, query="q"):
    return {"unique_sql_id": sid, "query": query, "calls": str(calls), "total_sec": "%.2f" % total_s,
            "cpu_sec": "%.2f" % (total_s / 2 if cpu_s is None else cpu_s)}


class Runner:
    def __init__(self, top_rows, snaps):
        self.top_rows, self.snaps, self.calls = top_rows, snaps, []

    def run(self, name, params=None):
        self.calls.append(name)
        if name == "wdr.top_sql":
            return self.top_rows
        if name == "topsql.snap_statement":
            out = self.snaps.get(params["snap"])
            assert params["limit"] == N.PROBE_WIDTH
            if isinstance(out, Exception):
                raise out
            return out
        raise AssertionError("测试没给 %s 的返回值" % name)


def _opt():
    o = Options(begin=BEGIN, end=END, top=10, thresholds=thresholds.default_thresholds())
    o.db_time_us = 2000 * 1_000_000
    return o


def test_a_statement_new_in_the_window_ranks_from_a_zero_start():
    r = Runner([stmt("1", 300), gap("2", 500)],
               {BEGIN: [snap("1", 9000, calls=100)],
                END: [snap("1", 9300, calls=110), snap("2", 500, calls=40, cpu_s=120.5)]})
    d = C.collect_topsql(r, _opt())
    assert [row[0] for row in d.rows] == ["2", "1"]
    new = d.rows[0]
    assert new[1:6] == ["40", "500.00", "120.50", "未采到", "未采到"] and new[6] == "25.00"
    assert new[-1].startswith(N.NEW_MARK) and "insert into t_demo_log" in new[-1]
    assert not d.rows[1][-1].startswith(N.NEW_MARK)
    assert d.notes["new_in_window"] == {"count": 1, "sql_ids": ["2"], "begin_complete": True}
    assert "window_gaps" not in d.notes and "缺少完整窗口耗时" not in d.footer
    assert "其中 1 条起点快照里没有、窗口内才出现，按起点为零计入排行" in d.footer
    assert "DB time:2(" in d.headline


def test_new_statements_beyond_the_capped_gap_list_are_found_from_the_end_snapshot():
    """wdr.top_sql 的缺口那一段按 sid 序限行,没返回的新语句从终点累计值里找。"""
    r = Runner([stmt("1", 300), gap("2", 50)],
               {BEGIN: [snap("1", 9000)], END: [snap("1", 9300), snap("2", 50), snap("3", 700, calls=3)]})
    d = C.collect_topsql(r, _opt())
    assert [row[0] for row in d.rows] == ["3", "1", "2"]
    assert d.notes["new_in_window"]["sql_ids"] == ["3", "2"]


def test_a_truncated_begin_fetch_keeps_them_as_missing_start(monkeypatch):
    monkeypatch.setattr(N, "PROBE_WIDTH", 2)
    r = Runner([stmt("1", 300), gap("2", 500)],
               {BEGIN: [snap("1", 9000), snap("8", 1)], END: [snap("2", 500)]})
    d = C.collect_topsql(r, _opt())
    assert [row[0] for row in d.rows] == ["1"]
    assert "无法按起点为零计算" in d.footer and "新进入末端可见集合，缺起点" in d.footer
    assert d.notes["new_in_window"]["begin_complete"] is False
    assert r.calls.count("topsql.snap_statement") == 1, "起点截断了就不必再取终点"


def test_an_empty_begin_fetch_is_not_taken_as_complete():
    r = Runner([stmt("1", 300), gap("2", 500)], {BEGIN: [], END: [snap("2", 500)]})
    d = C.collect_topsql(r, _opt())
    assert [row[0] for row in d.rows] == ["1"] and d.notes["window_gaps"][0]["sql_id"] == "2"


def test_only_end_only_gaps_are_converted():
    """两端未完整配对(partial_endpoints)的不是「起点没有」,不按起点为零算。"""
    r = Runner([stmt("1", 300), gap("2", 500), gap("4", 800, status="partial_endpoints")],
               {BEGIN: [snap("1", 9000)], END: [snap("2", 500), snap("4", 800)]})
    d = C.collect_topsql(r, _opt())
    assert [row[0] for row in d.rows] == ["2", "1"]
    assert [g["sql_id"] for g in d.notes["window_gaps"]] == ["4"]


def test_no_extra_queries_without_end_only_statements():
    r = Runner([stmt("1", 300)], {})
    C.collect_topsql(r, _opt())
    assert "topsql.snap_statement" not in r.calls


def test_a_failed_probe_keeps_the_gaps_and_says_why():
    r = Runner([stmt("1", 300), gap("2", 500)], {BEGIN: access.QueryError("超时")})
    d = C.collect_topsql(r, _opt())
    assert [row[0] for row in d.rows] == ["1"]
    assert "取起点、终点的语句累计值失败" in d.footer and d.notes["window_gaps"][0]["sql_id"] == "2"


def test_zero_start_rejects_values_that_are_not_numbers():
    fresh = N.zero_start(Runner([], {BEGIN: [snap("1", 1)], END: [dict(snap("2", 5), total_sec="")]}),
                         BEGIN, END, set(), {"2": {"sql_id": "2", "reason": N._END_ONLY, "query": "q"}})
    assert fresh.items == () and set(fresh.rest) == {"2"} and fresh.begin_complete is True
