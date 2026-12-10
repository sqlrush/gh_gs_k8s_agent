"""health 的「按应用的连接」表进台账(common/skillrecord/health.py,1.6.1-r2)。

钉住:应用名是对象(连接类问题按应用点名时证据门认得出);连接数、其中空闲、客户端地址数是指标且原样取值;
两列「多久」只进摘要,不当数值指标。样例是通用的假名字。
"""
from common import skillrecord
from common.skillrecord import health

AT = "2026-03-01 10:00:00"
HEADERS = ["应用", "连接数", "其中空闲", "客户端地址数", "最早一条已连多久", "最晚一条多久前建立"]
PAYLOAD = {
    "conn": "api/10-0-0-1-db", "target": "", "checked_at": AT, "overall": 1,
    "dims": [{"dimension": health.APPS_DIM, "available": True, "headline": "按应用的连接", "headers": HEADERS,
              "rows": [["app-x", "197", "160", "4", "1.3 小时", "2 分钟"],
                       ["app-y", "78", "70", "2", "15.4 天", "15.4 天"]]}],
    "findings": [],
}


def _items():
    return [i for i in skillrecord.convert("gaussdb-health", PAYLOAD, dims=[skillrecord.ALL_DIMS])
            if i["objects"] and i["objects"][0] in ("app-x", "app-y")]


def test_app_names_are_objects_and_counts_are_verbatim():
    items = _items()
    got = {(i["objects"][0], i["metric"]): i["value"] for i in items}
    assert got[("app-x", "连接数")] == "197" and got[("app-x", "其中空闲")] == "160"
    assert got[("app-y", "客户端地址数")] == "2"
    assert all(i["ts"] == AT for i in items)


def test_age_columns_are_text_not_metrics():
    items = _items()
    assert not any(i["metric"] in ("最早一条已连多久", "最晚一条多久前建立") for i in items)
    assert any("1.3 小时" in i["summary"] for i in items if i["objects"][0] == "app-x")
