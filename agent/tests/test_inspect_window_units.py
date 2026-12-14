"""触发报文里的时间窗 → 首诊 begin/end(rounds.window_of)。

调度方发来的时刻常带时区(「2026-12-12 13:57:04+08:00」,ISO 的 T 与 Z 也有),中间件的时间参数只收
'yyyy-MM-dd HH:mm:ss'(带后缀会被整条拒掉,时段类首诊全部查不成)。window_of 要把带时区的绝对时刻换成
数据库所在时区的钟点;不带时区的照旧当数据库时钟;「30m-ago」「now」这类相对写法仍交给 absolute_times。
"""
import datetime as _dt
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common.inspect import rounds  # noqa: E402
from common.inspect.trigger import Trigger  # noqa: E402

NOW = _dt.datetime(2026, 12, 12, 18, 0, 0, tzinfo=_dt.timezone(_dt.timedelta(hours=8)))


def _trig(window=None, alert=None, text=""):
    return Trigger(instance="10.0.0.9", raw="{}", form="json", text=text, window=window or {}, alert=alert or {})


@pytest.mark.parametrize("given,tz,want", [
    ("2026-12-12 13:57:04+08:00", "Asia/Shanghai", "2026-12-12 13:57:04"),
    ("2026-12-12 13:57:04+0800", "PRC", "2026-12-12 13:57:04"),
    ("2026-12-12T13:57:04+08:00", "", "2026-12-12 13:57:04"),          # 库时区未知按东八区
    ("2026-12-12 13:57:04.250+08:00", "Asia/Shanghai", "2026-12-12 13:57:04"),
    ("2026-12-12T05:57:04Z", "Asia/Shanghai", "2026-12-12 13:57:04"),
    ("2026-12-12 13:57:04+08:00", "UTC", "2026-12-12 05:57:04"),       # 库在 UTC:按偏移换算,不是截前 19 位
    ("2026-12-12 13:57:04", "UTC", "2026-12-12 13:57:04"),             # 不带时区:本来就是数据库时钟
])
def test_window_with_timezone_becomes_db_clock_text(given, tz, want):
    begin, end = rounds.window_of(_trig(window={"from": given, "to": given}), tz, NOW)
    assert (begin, end) == (want, want)


def test_alert_starts_at_with_offset_is_stripped_to_db_clock():
    trig = _trig(alert={"name": "CPU使用率过高", "starts_at": "2026-12-12 17:12:00+08:00"})
    assert rounds.window_of(trig, "Asia/Shanghai", NOW) == ("2026-12-12 16:57:00", "2026-12-12 18:00:00")


def test_alert_window_starts_before_the_alert_and_ends_when_the_trigger_arrives():
    """告警滞后于异常起点(要连续几个采集周期越线才报):起点往前留 15 分钟;终点取收到触发的此刻(库钟),
    首诊才走时段模式(快照对、计划变化、时段实测)。巡检自己的时间窗仍是开放的(台账标记不写终点)。"""
    trig = _trig(alert={"name": "CPU使用率过高", "starts_at": "2026-12-12 17:12:00"})
    assert rounds.window_of(trig, "Asia/Shanghai", NOW) == ("2026-12-12 16:57:00", "2026-12-12 18:00:00")
    assert rounds.open_ended(trig) and not rounds.open_ended(_trig(window={"from": "30m-ago", "to": "now"}))
    assert not rounds.open_ended(_trig())
    later = _trig(alert={"name": "CPU使用率过高", "starts_at": "2026-12-12 18:20:00"})     # 起点晚于此刻(钟差)
    assert rounds.window_of(later, "Asia/Shanghai", NOW) == ("2026-12-12 18:05:00", "")
    loose = _trig(alert={"name": "CPU使用率过高", "starts_at": "刚才"})
    assert rounds.window_of(loose, "Asia/Shanghai", NOW) == ("刚才", "")
    explicit = _trig(window={"from": "2026-12-12 17:00:00", "to": "2026-12-12 17:30:00"},
                     alert={"name": "CPU使用率过高", "starts_at": "2026-12-12 17:12:00"})
    assert rounds.window_of(explicit, "Asia/Shanghai", NOW) == ("2026-12-12 17:00:00", "2026-12-12 17:30:00")


def test_relative_forms_still_go_through_absolute_times():
    trig = _trig(window={"from": "30m-ago", "to": "now"})
    assert rounds.window_of(trig, "Asia/Shanghai", NOW) == ("2026-12-12 17:30:00", "2026-12-12 18:00:00")


def test_unparseable_text_is_left_as_is_for_the_skill_to_reject():
    trig = _trig(window={"from": "昨天上午", "to": ""})
    assert rounds.window_of(trig, "Asia/Shanghai", NOW) == ("昨天上午", "")


# ---------------------------------------------------------------- 告警已恢复:按告警时段重跑首诊

from types import SimpleNamespace  # noqa: E402

from common.inspect import analysis, platform_probe  # noqa: E402
from common.inspect.trigger import parse  # noqa: E402

ALERT = '{"instance": "10.0.0.9", "alert": {"name": "CPU使用率过高", "metric": "cpu_usage", "starts_at": "2026-12-12 17:12:00"}}'


def _round(monkeypatch, verdict, raw=ALERT, budget=30, fail=False):
    calls = []

    def triage(inputs, closed=False):
        calls.append(closed)
        if closed and fail:
            raise RuntimeError("库连不上")
        return SimpleNamespace(name="时段" if closed else "此刻", changes=None, skipped_items=())
    monkeypatch.setattr(rounds, "_triage", triage)
    monkeypatch.setattr(rounds, "_probe", lambda inputs, deadline: platform_probe.ProbeResult())
    monkeypatch.setattr(rounds, "_alert", lambda inputs: analysis.Bridged(
        analysis.ALERTCHECK, value=SimpleNamespace(verdict=verdict, basis="")))
    inputs = rounds.Inputs(trigger=parse(raw), level="L2", runner=None, instance_key="k", env_profile=None,
                           handle="h", mgmt=None, begin="2026-12-12 16:57:00", end="2026-12-12 18:00:00")
    return rounds.round_one(inputs, budget), calls


@pytest.mark.parametrize("verdict", ["confirmed", "metric_mismatch", "n/a"])
def test_live_alert_keeps_the_current_moment_triage(monkeypatch, verdict):
    one, calls = _round(monkeypatch, verdict)
    assert calls == [False] and one.pack.name == "此刻" and one.failures == ()


@pytest.mark.parametrize("verdict", ["recovered", "not_reproduced"])
def test_settled_alert_reruns_triage_on_the_alert_window(monkeypatch, verdict):
    one, calls = _round(monkeypatch, verdict)
    assert calls == [False, True] and one.pack.name == "时段" and one.failures == ()


def test_rerun_failure_or_no_time_is_said_not_swallowed(monkeypatch):
    one, _calls = _round(monkeypatch, "recovered", fail=True)
    assert one.pack.name == "此刻" and "首诊（告警时段）" in one.failures[0] and "保留此刻" in one.failures[0]
    one, calls = _round(monkeypatch, "recovered", budget=5)
    assert calls == [False] and "时间不够" in one.failures[0]


def test_explicit_window_is_not_rerun(monkeypatch):
    raw = ('{"instance": "10.0.0.9", "window": {"from": "2026-12-12 17:00:00", "to": "2026-12-12 18:00:00"}, '
           '"alert": {"name": "CPU使用率过高", "starts_at": "2026-12-12 17:12:00"}}')
    _one, calls = _round(monkeypatch, "recovered", raw=raw)
    assert calls == [False]


def test_first_triage_of_an_alert_only_inspection_gets_no_end(monkeypatch):
    seen = {}

    class Pack:
        @staticmethod
        def collect_triage(runner, profile=None, **kw):
            seen.update(kw)
            return "pack"
    import common.triage.pack as tpack
    monkeypatch.setattr(tpack, "collect_triage", Pack.collect_triage)
    inputs = rounds.Inputs(trigger=parse(ALERT), level="L2", runner=None, instance_key="k", env_profile=None,
                           handle="h", begin="2026-12-12 16:57:00", end="2026-12-12 18:00:00")
    rounds._triage(inputs)
    assert (seen["begin_time"], seen["end_time"]) == ("2026-12-12 16:57:00", "")
    rounds._triage(inputs, closed=True)
    assert seen["end_time"] == "2026-12-12 18:00:00"
