"""技能实测转台账条目 · sqltune 的突然变慢 / 持续变慢(common/skillrecord/sqltune.py,v1.6.1 r2)。

钉住:有快照时刻时口径照报告写「变慢始于快照 A 到快照 B 之间」,不写「HH:00 那一小时」(小时标按结束快照取整,
会被读成整点才开始变慢);ts / begin / end 不变(台账比对评估窗口的行为不变);耗时与倍数按报告正文取 1 位小数,
不改传入的 JSON;没记快照时刻时退回小时 / 时段口径。样例是通用假数据。
"""
import copy
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.skillrecord import sqltune  # noqa: E402

HOUR, LAST = "2026-03-01 10:00", "2026-03-01 13:00"
POINTS = [{"hour": "2026-03-01 09:00", "calls": 100, "total_ms": 500.0,
           "since": "2026-03-01 08:06", "until": "2026-03-01 09:06"},
          {"hour": HOUR, "calls": 120, "total_ms": 9000.0, "since": "2026-03-01 09:06", "until": "2026-03-01 10:06"},
          {"hour": LAST, "calls": 90, "total_ms": 7000.0, "since": "2026-03-01 12:06", "until": "2026-03-01 13:06"}]
JUMP = {"hour": HOUR, "avg_ms": 75.04321987, "baseline_ms": 5.06123, "ratio": 14.8271}
SHIFT = {"hour": HOUR, "last_hour": LAST, "hours": 4, "avg_ms": 40.0666, "baseline_ms": 4.0333,
         "ongoing": False, "ratio": 9.93422}


def _trend(points=POINTS, jump=JUMP, shift=None):
    return {"stats": None, "points": points, "resets": [], "jump": jump, "shift": shift, "history": [],
            "changes": [], "trend_note": "", "plan_note": ""}


def _items(trend, category):
    payload = {"sql_id": "123456", "plan_skipped": "写语句不取计划", "trend": trend}
    return {i["metric"]: i for i in sqltune.convert(payload) if i["category"] == category}


def test_jump_scope_is_the_snapshot_span_not_the_hour_label():
    got = _items(_trend(), "突然变慢")
    span = "变慢始于快照 2026-03-01 09:06 到快照 2026-03-01 10:06 之间"
    assert all(i["scope"] == span and i["summary"].startswith(span) for i in got.values())
    assert not any("那一小时" in i["summary"] or "该小时" in i["summary"] for i in got.values())
    assert got["倍数"]["ts"] == "2026-03-01 10:00:00"          # 比对评估窗口的时刻不变


def test_jump_values_use_the_report_precision_without_touching_the_payload():
    trend = _trend()
    before = copy.deepcopy(trend)
    got = _items(trend, "突然变慢")
    assert got["这一段平均耗时(ms)"]["value"] == 75.0
    assert got["此前基线中位数(ms)"]["value"] == 5.1 and got["倍数"]["value"] == 14.8
    assert "= 75.0" in got["这一段平均耗时(ms)"]["summary"]
    assert trend == before


def test_shift_scope_names_onset_span_and_end_snapshot():
    got = _items(_trend(jump=None, shift=SHIFT), "持续变慢")
    label = "变慢始于快照 2026-03-01 09:06 到快照 2026-03-01 10:06 之间，快照 2026-03-01 13:06 之后回落"
    assert all(i["scope"] == label for i in got.values())
    assert got["倍数"]["ts"] == "2026-03-01 13:00:00"
    assert got["这段加权平均耗时(ms)"]["value"] == 40.1 and got["倍数"]["value"] == 9.9
    assert got["持续小时数"]["value"] == 4 and got["仍在持续"]["value"] is False


def test_ongoing_shift_says_not_yet_recovered():
    got = _items(_trend(jump=None, shift=dict(SHIFT, ongoing=True)), "持续变慢")
    assert got["倍数"]["scope"].endswith("之间，到最近一小时仍未回落")


def test_without_snapshot_times_falls_back_to_hour_and_window():
    bare = [dict(p, since="", until="") for p in POINTS]
    jump = _items(_trend(points=bare), "突然变慢")
    assert jump["倍数"]["scope"] == "2026-03-01 10:00 那一小时" and jump["倍数"]["ts"] == "2026-03-01 10:00:00"
    shift = _items(_trend(points=bare, jump=None, shift=SHIFT), "持续变慢")
    assert shift["倍数"]["scope"] == "持续变慢时段 2026-03-01 10:00 – 2026-03-01 13:00"


def test_ratio_is_recomputed_like_the_report_not_rounded_twice():
    # JSON 里的 ratio 已取 2 位(x.x5),再取 1 位会比报告的 %.1f 少 0.1;按原始耗时重算后与报告一致
    jump = {"hour": HOUR, "avg_ms": 42.92685, "baseline_ms": 0.5, "ratio": round(42.92685 / 0.5, 2)}
    got = _items(_trend(jump=jump), "突然变慢")
    assert got["倍数"]["value"] == float("%.1f" % (42.92685 / 0.5)) == 85.9
    no_base = _items(_trend(jump=dict(jump, baseline_ms=0)), "突然变慢")
    assert no_base["倍数"]["value"] == round(jump["ratio"], 1)
