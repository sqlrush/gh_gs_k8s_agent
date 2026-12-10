"""表尾合计行(「其余 N 个…」)不当对象进台账(common/skillrecord/base.py、dims.py,1.6.1-r2)。

技能把没逐个列出的对象并成表尾一行(如「按应用的连接」表末行「其余 K 个应用」,连接数、空闲数是这些应用的合计)。
钉住:这一行不出对象条目、不进发现的候选对象;只记一条说明(对象「实例」、confirmed=False),数字照抄;
普通行不受影响;合计行不占逐行明细的行数上限。样例是通用的假名字和假数字。
"""
from common import skillrecord
from common.skillrecord import base, dims, health

AT = "2026-03-01 10:00:00"
HEADERS = ["应用", "连接数", "其中空闲", "客户端地址数", "最早一条已连多久", "最晚一条多久前建立"]
ROLLUP = "其余 3 个应用"


def _payload(rows, findings=()):
    return {"conn": "api/x", "target": "", "checked_at": AT, "overall": 1,
            "dims": [{"dimension": health.APPS_DIM, "available": True, "headline": "按应用的连接",
                      "headers": HEADERS, "rows": rows}],
            "findings": list(findings)}


ROWS = [["app-x", "197", "160", "4", "1.3 小时", "2 分钟"],
        ["app-y", "78", "70", "2", "15.4 天", "15.4 天"],
        [ROLLUP, "41", "33", "", "", ""]]


def _convert(payload, with_dims=True):
    return skillrecord.convert("gaussdb-health", payload, dims=[skillrecord.ALL_DIMS] if with_dims else None)


def _objects(items):
    return {o for i in items for o in i["objects"]}


def test_rollup_row_is_not_an_object():
    items = _convert(_payload(ROWS))
    assert not any(o.startswith("其余") for o in _objects(items))
    assert {"app-x", "app-y"} <= _objects(items)


def test_rollup_row_becomes_one_background_note_with_verbatim_counts():
    notes = [i for i in _convert(_payload(ROWS)) if ROLLUP in str(i["value"])]
    assert len(notes) == 1
    note = notes[0]
    assert note["metric"] == "说明" and note["objects"] == [base.INSTANCE] and note["confirmed"] is False
    assert "连接数 41" in note["value"] and "其中空闲 33" in note["value"] and "客户端地址数" not in note["value"]
    assert note["category"] == health.APPS_DIM and note["ts"] == AT and ROLLUP in note["summary"]


def test_rollup_note_is_detail_like_other_rows():
    assert not any(ROLLUP in str(i["value"]) or ROLLUP in i["summary"] for i in _convert(_payload(ROWS), False))


def test_plain_rows_unchanged():
    got = {(i["objects"][0], i["metric"]): i["value"] for i in _convert(_payload(ROWS)) if i["objects"][0] == "app-x"}
    assert got[("app-x", "连接数")] == "197" and got[("app-x", "其中空闲")] == "160"


def test_rollup_does_not_take_a_detail_row_slot():
    apps = [["app-%02d" % n, str(100 - n), "1", "1", "", ""] for n in range(base.DETAIL_ROW_LIMIT)]
    items = _convert(_payload(apps + [[ROLLUP, "9", "2", "", "", ""]]))
    assert {"app-%02d" % n for n in range(base.DETAIL_ROW_LIMIT)} <= _objects(items)
    assert any(ROLLUP in str(i["value"]) for i in items)


def test_finding_candidates_skip_the_rollup_row():
    f = {"dimension": health.APPS_DIM, "code": "X", "severity": 2, "metric": "连接最多的应用 app-x",
         "value": "197 条；%s合计 41 条" % ROLLUP, "threshold": "", "evidence": ""}
    found = [i for i in _convert(_payload(ROWS, [f])) if i["metric"] == f["metric"]]
    assert found and found[0]["objects"] == ["app-x"]


def test_fallback_table_rollup_row_is_not_an_object():
    dim = {"dimension": "某张没登记的表", "available": True, "headers": ["对象", "数量", "大小"],
           "rows": [["obj-a", "3", "10"], ["其他 5 条", "8", "20"]]}
    rules = dims.DimsRules(source="t", specs={}, scope_of=lambda d: base.Scope(label="当前值", ts=AT))
    items = dims.convert({"dims": [dim]}, rules)
    assert "obj-a" in _objects(items) and not any(o.startswith("其他") for o in _objects(items))
    assert [i["metric"] for i in items if "其他 5 条" in str(i["value"])] == ["说明"]


def test_is_rollup_needs_a_count():
    assert base.is_rollup({"应用": "其余 12 个应用"}, ("应用",))
    assert not base.is_rollup({"应用": "其余应用"}, ("应用",))
    assert not base.is_rollup({"应用": "其他系统"}, ("应用",))
    assert not base.is_rollup({"应用": "app-其余 3 个"}, ("应用",))
