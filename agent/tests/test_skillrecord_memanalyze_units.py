"""技能实测转台账条目 · memanalyze(common/skillrecord/memanalyze.py)。

钉住:内存大小原样取自 JSON(「31.97 GB」不换算成 MB);snapshot 是此刻(JSON 里没有取数时刻,ts 留空不编);
history 的时段类维度用所问时段,逐分钟 / 逐条语句的行按行里的时刻;技能自己标「推断」的列记成 inferred;
实时视图在 history 里不可用时记「不可用」。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402

ALL = [skillrecord.ALL_DIMS]   # 这里钉的是每格怎么转,连逐行明细一起要


def _dim(name, headers, rows, headline="", available=True):
    return {"dimension": name, "available": available, "headline": headline or name + " 概况",
            "source": "view", "headers": headers, "rows": rows}


def _f(dim, code, metric, value):
    return {"dimension": dim, "code": code, "severity": 2, "metric": metric, "value": value,
            "threshold": ">=1", "evidence": "依据", "sql_id": "", "skill": ""}


SNAP = {
    "conn": "api/10-0-0-1-db", "target": "实时快照（Top 20）", "mode": "snapshot", "overall": 2,
    "capability": {"gucs": {"work_mem": "65536"}}, "catalog": {}, "notes": [],
    "dims": [
        _dim("L1 实例内存", ["内存类型", "大小"], [["dynamic_used_memory", "14.61 GB"], ["max_dynamic_memory", "31.97 GB"],
                                             ["dynamic_peak_memory", "31.97 GB"]],
             headline="动态内存 14.61 GB / 31.97 GB（45.7%），历史峰值 31.97 GB（100.0%）"),
        _dim("L2 内存上下文", ["memory context", "total", "free", "used", "占比", "归类"],
             [["CtxA", "785 MB", "50 MB", "735 MB", "31.3%", "元数据 / 计划缓存"]]),
        _dim("L3 会话", ["会话", "用户", "应用", "状态", "已用", "峰值", "SQL"],
             [["111.222", "u1", "app-a", "idle", "5 MB", "1.16 GB", "SELECT 1"]]),
        _dim("L4 SQL", ["query_id", "开始时间", "耗时(ms)", "内存(执行历史)", "SQL"],
             [["3003", "2026-03-01 08:15:21", "246001", "1.16 GB", "SELECT 2"]]),
        _dim("L6 配置面", ["GUC", "值"], [["work_mem", "64 MB"], ["max_connections", "2000"]]),
    ],
    "findings": [_f("L2 内存上下文", "MEM_CONTEXT_DOMINANT", "context CtxA 占比", "31.3%"),
                 _f("L3 会话", "MEM_SESSION_HOG", "单会话峰值内存", "1.16 GB")],
}

HIST = {
    "conn": "c", "target": "历史回溯", "mode": "history", "overall": 2, "capability": {}, "catalog": {}, "notes": ["说明"],
    "window": {"begin": "2026-03-01 23:30:00", "end": "2026-03-02 00:30:00",
               "baseline_begin": "2026-03-01 22:30:00", "baseline_end": "2026-03-01 23:30:00"},
    "dims": [
        _dim("时段内的活跃会话", ["分钟", "平均活跃会话（合计）", "主要应用（平均活跃会话）"],
             [["23:59", "40.0", "app-a 20.00"], ["00:01", "700.5", "app-a 690.00、app-b 5.00"]]),
        _dim("时段内建立的连接", ["应用", "此刻连接", "所问时段内建立", "时段内最早", "时段内最晚", "最老一条建立于"],
             [["app-a", "197", "190", "03-01 23:35:26", "03-02 00:20:07", "03-01 23:35"]]),
        _dim("L2 内存上下文", None, [], headline="不可用：实时视图，history 模式回看不了", available=False),
        _dim("L5 算子", ["unique_sql_id", "单条内存（执行历史）", "大内存算子（推断，依据执行计划）", "SQL"],
             [["3003", "1.16 GB", "推断：HashAggregate ≈ 94.8 MB（这是推断值，非实测内存）", "SELECT 2"]]),
    ],
    "findings": [_f("时段内建立的连接", "MEM_CONN_BURST", "时段内集中建立的连接", "app-a 190 条")],
}


def _by(items, category, metric, obj=None):
    out = [i for i in items if i["category"] == category and i["metric"] == metric
           and (obj is None or obj in i["objects"])]
    assert out, (category, metric, obj)
    return out[0]


def test_snapshot_memory_values_are_verbatim_and_now():
    items = skillrecord.convert("gaussdb-memanalyze", SNAP, dims=ALL)
    for i in items:
        assert i["objects"] and i["metric"] and str(i["value"]) in i["summary"] and i["scope"] in i["summary"], i
    peak = _by(items, "L1 实例内存", "dynamic_peak_memory")
    assert peak["value"] == "31.97 GB" and peak["objects"] == ["实例"] and peak["ts"] == ""
    assert peak["scope"].startswith("此刻") and peak["source"] == "gaussdb-memanalyze snapshot"
    assert _by(items, "L2 内存上下文", "used", "CtxA")["value"] == "735 MB"
    sess = _by(items, "L3 会话", "峰值", "111.222")
    assert sess["value"] == "1.16 GB" and "app-a" in sess["summary"]
    sql = _by(items, "L4 SQL", "内存(执行历史)", "3003")
    assert sql["value"] == "1.16 GB" and sql["ts"] == "2026-03-01 08:15:21"            # 执行历史按语句开始时刻
    assert _by(items, "L6 配置面", "work_mem")["value"] == "64 MB"
    hog = next(i for i in items if i["metric"] == "context CtxA 占比")
    assert hog["objects"] == ["CtxA"] and "MEM_CONTEXT_DOMINANT" in hog["summary"]
    assert not any("10-0-0-1" in str(i) for i in items)


def test_history_uses_the_asked_window_and_row_times():
    items = skillrecord.convert("gaussdb-memanalyze", HIST, dims=ALL)
    minutes = [i for i in items if i["metric"] == "平均活跃会话（合计）"]
    assert [(i["value"], i["ts"]) for i in minutes] == [("40.0", "2026-03-01 23:59:00"), ("700.5", "2026-03-02 00:01:00")]
    assert "app-a 690.00" in minutes[1]["summary"]
    built = _by(items, "时段内建立的连接", "所问时段内建立", "app-a")
    assert built["value"] == "190" and built["ts"] == "2026-03-02 00:30:00"
    assert "所问时段 2026-03-01 23:30:00 – 2026-03-02 00:30:00" in built["summary"]
    burst = next(i for i in items if i["metric"] == "时段内集中建立的连接")
    assert burst["objects"] == ["app-a"] and burst["value"] == "app-a 190 条"
    gone = [i for i in items if i["category"] == "L2 内存上下文"]
    assert [i["metric"] for i in gone] == ["不可用"]
    guess = _by(items, "L5 算子", "大内存算子（推断，依据执行计划）", "3003")
    assert guess["kind"] == "inferred" and _by(items, "L5 算子", "单条内存（执行历史）", "3003")["kind"] == "measured"
    assert items[0]["source"] == "gaussdb-memanalyze history"


def test_memanalyze_rejects_non_dict():
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert("gaussdb-memanalyze", [])
