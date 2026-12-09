"""技能实测转台账条目 · wdr(common/skillrecord/wdr.py,对应 wdr collect --format json)。

钉住:各维度都是两次快照之间的增量,时间口径写明快照号与起止(ts 取终点,只到分钟的补成秒);
数字原样取自表格;Top SQL 的对象是 sql_id、语句只进摘要;表后附注、排除的系统 SQL 各记一条;
发现在指标 / 数值里没点名时,从依据里认出 sql_id(整词匹配,「40」不算出现在「4001」里);
维度不可用记「不可用」、快照窗口读不到记一条;连接名(带地址)不进台账。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402
from common.skillrecord import wdr  # noqa: E402   这一版没登记进 record,直接测模块(连逐行明细)

SKILL = "gaussdb-wdr"


def _dim(name, headers, rows, headline="", **extra):
    d = {"dimension": name, "available": True, "headline": headline or name + " 概况", "headers": headers, "rows": rows}
    return dict(d, **extra)


def _f(dim, code, metric, value, evidence="依据"):
    return {"dimension": dim, "code": code, "severity": 2, "metric": metric, "value": value,
            "threshold": ">50%", "evidence": evidence, "sql_id": "", "skill": ""}


WDR = {
    "conn": "api/10-0-0-9-db", "target": "",
    "window": {"begin_id": 11, "end_id": 12, "begin_ts": "2026-03-01 09:41", "end_ts": "2026-03-01 10:41",
               "duration_min": 60, "scope": "node", "node": "dn_6001", "wdr_enabled": True},
    "dims": [
        _dim("Load Profile", ["DB time(s)", "CPU time(s)", "CPU占DBtime%", "commits", "平均并发活跃会话"],
             [["245277.11", "74683.37", "30.45", "10812966", "68.13"]]),
        _dim("Top SQL", ["sql_id", "calls", "elapsed_s", "cpu_s", "占DB time%", "query"],
             [["4001", "3498147", "4512.61", "2483.68", "1.84", "SELECT a FROM s1.t1…〔截断〕"],
              ["40", "12", "3.00", "1.00", "0.01", "SELECT 1"], ["45", "9", "2.00", "1.00", "0.01", "SELECT 2"]],
             footer="另有 1 条系统 SQL 未列入(合计 22380 秒)",
             notes={"excluded": ["4009"], "excluded_seconds": 22379.86, "unresolved": 0}),
        _dim("Wait Events / Classes", ["等待类", "waits", "wait_s", "占比%", "主要事件"],
             [["LOCK_EVENT", "1480514", "108254.30", "80.58", "relation 96408.38s"]]),
        {"dimension": "Cache / Memory", "available": False, "headline": "不可用：视图不存在", "note": "视图不存在"},
    ],
    "sql_texts": {"4001": "SELECT a FROM s1.t1 WHERE k = $1"}, "sql_plans": {},
    "findings": [
        _f("Wait Events / Classes", "WDR_WAIT_CLASS_SKEW", "等待类倾斜", "LOCK_EVENT 81%"),
        _f("Top SQL", "WDR_TOPSQL_CPU_HEAVY", "高耗时且 CPU 占主导", "CPU 时间/耗时 55%（4513s × 3498147 次）",
           evidence="snap_summary_statement：sqlid 4001（SELECT a FROM s1.t1）累计 CPU 时间较高。"),
    ],
    "overall": 2, "native": {"generated": False, "bytes": 0}, "unavailable": {"count": 1, "total": 5, "items": []},
}


def _by(items, category, metric, obj=None):
    out = [i for i in items if i["category"] == category and i["metric"] == metric
           and (obj is None or obj in i["objects"])]
    assert out, (category, metric, obj)
    return out[0]


def test_window_values_are_verbatim_with_snapshot_scope():
    items = wdr.convert(WDR)
    for i in items:
        assert i["objects"] and i["metric"] and i["scope"], i
        assert str(i["value"]) in i["summary"] and i["scope"] in i["summary"], i
    assert not any("10-0-0-9" in str(i) for i in items)
    db = _by(items, "Load Profile", "DB time(s)")
    assert db["value"] == "245277.11" and db["objects"] == ["实例"] and db["ts"] == "2026-03-01 10:41:00"
    assert "快照 11 → 12" in db["scope"] and "2026-03-01 09:41 – 2026-03-01 10:41" in db["scope"]
    assert db["source"] == "gaussdb-wdr collect"
    cpu = _by(items, "Top SQL", "cpu_s", "4001")
    assert cpu["value"] == "2483.68" and cpu["objects"] == ["4001"] and "SELECT a FROM s1.t1" in cpu["summary"]
    assert not [i for i in items if i["metric"] == "query"]
    assert _by(items, "Wait Events / Classes", "占比%", "LOCK_EVENT")["value"] == "80.58"


def test_footer_excluded_and_unavailable():
    items = wdr.convert(WDR)
    foot = _by(items, "Top SQL", "附注")
    assert foot["value"] == "另有 1 条系统 SQL 未列入(合计 22380 秒)"
    excluded = _by(items, "Top SQL", "未列入的系统 SQL 合计耗时(s)", "4009")
    assert excluded["value"] == 22379.86 and excluded["ts"] == "2026-03-01 10:41:00"
    assert [i["metric"] for i in items if i["category"] == "Cache / Memory"] == ["不可用"]


def test_findings_name_sql_from_evidence_by_whole_word():
    items = wdr.convert(WDR)
    heavy = next(i for i in items if i["metric"] == "高耗时且 CPU 占主导")
    assert heavy["objects"] == ["4001"] and "WDR_TOPSQL_CPU_HEAVY" in heavy["summary"]
    skew = next(i for i in items if i["metric"] == "等待类倾斜")
    assert skew["objects"] == ["LOCK_EVENT"]


def test_window_error_is_recorded():
    broken = {"conn": "c", "target": "", "window": {"begin_id": 0, "end_id": 0, "begin_ts": "", "end_ts": ""},
              "dims": [], "findings": [], "window_error": "快照表读不到"}
    items = wdr.convert(broken)
    assert [(i["category"], i["metric"], i["value"]) for i in items] == [("快照窗口", "不可用", "快照表读不到")]


@pytest.mark.parametrize("bad", [{"window": {}}, {"dims": []}])
def test_wdr_rejects_other_shapes(bad):
    with pytest.raises(skillrecord.RecordError):
        wdr.convert(bad)
