"""同一本首诊台账里的时刻统一按库钟点,且按库钟点比较(common/triage/obs_clock.py 及其调用处)。

台账里首诊条目、record 条目的采样时刻是库钟点(不带时区);判断「是不是本轮首诊开始后采的」时却拿它按东八区解析后
与首诊开始的真实时刻(epoch)比 —— 库钟落后东八区墙钟时(库在别的时区,或库钟与本机钟整体错开),刚采的证据
全被当成首诊开始前的旧记录,处置候选、知识库核对都看不到它们。钉住:
  1. naive_shift_s:不带时区的串按库钟偏移换参照系;带时区的、档案里没有偏移的为 0(与原来相同);
  2. 首诊开始后采的库钟点证据算本轮的,开始前的不算 —— 库钟领先、落后、一致三种情况都对;
     库钟与东八区一致、档案没有偏移、带时区的旧写法,结果与原来逐条相同;
  3. 建档时刻(env.profile 条目的 ts)按库钟点写;没有偏移时原样;
  4. 变更里「最近重启过」拿库的此刻比库的启动时刻。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys
import types

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common import timeline as tl  # noqa: E402
from common.env_profile import schema, store  # noqa: E402
from common.grmp.safe_call import SafeResult  # noqa: E402
from common.triage import candidates, changes, obs_clock, reltime, time_model  # noqa: E402

KEY = "inst__db"
START_UTC = dt.datetime(2026, 3, 1, 2, 0, 0, tzinfo=dt.timezone.utc)      # 首诊开始的真实时刻
STARTED_AT = START_UTC.timestamp()
SHANGHAI_MIN = 480


def _save(tmp_path, monkeypatch, offset_min):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    if offset_min is not None:
        clock = schema.DbClock(offset_min=offset_min, measured_utc="2026-03-01T01:00:00Z")
        assert store.save_profile(schema.EnvProfile(instance_key=KEY, db_clock=clock)) is not None


def _db_text(offset_min, seconds_after_start, fmt="%Y-%m-%d %H:%M:%S"):
    at = START_UTC.replace(tzinfo=None) + dt.timedelta(minutes=offset_min, seconds=seconds_after_start)
    return at.strftime(fmt)


def _ledger():
    return types.SimpleNamespace(eval_window={"begin": "now", "end": "now", "mode": "now"},
                                 started_at=STARTED_AT, instance_key=KEY)


def _current(ts):
    return candidates._current_record(types.SimpleNamespace(ts=ts), _ledger())


# ---------------------------------------------------------------- 1. 换参照系
def test_naive_shift_rules(tmp_path, monkeypatch):
    _save(tmp_path, monkeypatch, SHANGHAI_MIN - 60)
    assert obs_clock.naive_shift_s("2026-03-01 09:00:00", KEY) == -3600.0
    assert obs_clock.naive_shift_s("09:00", KEY) == -3600.0
    assert obs_clock.naive_shift_s("2026-03-01 09:00:00+08:00", KEY) == 0.0
    assert obs_clock.naive_shift_s("2026-03-01T09:00:00Z", KEY) == 0.0
    assert obs_clock.naive_shift_s("", KEY) == 0.0
    assert obs_clock.naive_shift_s("2026-03-01 09:00:00", "no-such-key") == 0.0


# ---------------------------------------------------------------- 2. 本轮采的才算
@pytest.mark.parametrize("offset_min", [SHANGHAI_MIN - 60, SHANGHAI_MIN - 7 * 60, SHANGHAI_MIN + 465, 0, -300])
def test_db_clock_samples_after_start_count_before_start_do_not(tmp_path, monkeypatch, offset_min):
    _save(tmp_path, monkeypatch, offset_min)
    assert _current(_db_text(offset_min, 2)) is True
    assert _current(_db_text(offset_min, -120)) is False
    assert _current(_db_text(offset_min, 30, "%H:%M")) is True          # 只到分钟的旧写法
    assert _current(_db_text(offset_min, -600, "%H:%M")) is False


@pytest.mark.parametrize("offset_min", [SHANGHAI_MIN, None])
@pytest.mark.parametrize("seconds", [-3600, -61, -1, 0, 1, 59, 3600])
def test_same_result_as_before_when_db_clock_is_shanghai_or_unknown(tmp_path, monkeypatch, offset_min, seconds):
    _save(tmp_path, monkeypatch, offset_min)
    ts = _db_text(SHANGHAI_MIN, seconds)
    old = tl.parse_ts(ts).timestamp() + 1 > STARTED_AT
    assert _current(ts) is old


def test_zoned_timestamps_are_compared_as_is(tmp_path, monkeypatch):
    _save(tmp_path, monkeypatch, SHANGHAI_MIN - 60)
    after = tl.format_ts(START_UTC + dt.timedelta(seconds=5))
    before = tl.format_ts(START_UTC - dt.timedelta(seconds=300))
    assert _current(after) is True and _current(before) is False


def test_window_mode_and_missing_ts_unchanged(tmp_path, monkeypatch):
    _save(tmp_path, monkeypatch, SHANGHAI_MIN - 60)
    assert _current("") is True
    window = types.SimpleNamespace(eval_window={"begin": "2026-03-01 08:00:00", "end": "2026-03-01 09:00:00",
                                                "mode": "window"}, started_at=STARTED_AT, instance_key=KEY)
    assert candidates._current_record(types.SimpleNamespace(ts="2026-03-01 08:30:00"), window) is True


# ---------------------------------------------------------------- 3. 建档时刻按库钟点写
def test_db_ts_converts_zoned_times(tmp_path, monkeypatch):
    _save(tmp_path, monkeypatch, SHANGHAI_MIN + 465)
    assert obs_clock.db_ts("2026-03-01T10:00:05+08:00", KEY) == "2026-03-01 17:45:05"
    assert obs_clock.db_ts("2026-03-01 10:00:05", KEY) == "2026-03-01 10:00:05"
    assert obs_clock.db_ts("2026-03-01T10:00:05+08:00", "no-such-key") == "2026-03-01T10:00:05+08:00"
    assert obs_clock.db_ts("", KEY) == ""


def _timeout_profile(offset_min):
    params = schema.ParamLayer(groups={"t": {"lockwait_timeout": "20s", "statement_timeout": "60s"}})
    clock = schema.DbClock(offset_min=offset_min, measured_utc="2026-03-01T01:00:00Z")
    return schema.EnvProfile(instance_key=KEY, built_at="2026-03-01T10:00:05+08:00", param_layer=params,
                             db_clock=clock)


@pytest.mark.parametrize("offset_min, want", [(SHANGHAI_MIN + 465, "2026-03-01 17:45:05"),
                                              (None, "2026-03-01T10:00:05+08:00")])
def test_profile_items_carry_db_clock_build_time(offset_min, want):
    seen = []
    time_model.add_lock_timeout(lambda *a, **kw: seen.append(kw["ts"]), _timeout_profile(offset_min),
                                include_statement_timeout=True)
    assert seen == [want, want]


# ---------------------------------------------------------------- 4. 最近重启按库的此刻
def _report(start_time, db_now, monkeypatch):
    monkeypatch.setattr(reltime, "local_now", lambda tz, now=None: db_now)
    res = {"env.fingerprint": SafeResult(script="env.fingerprint", ok=True, rows=({"start_time": start_time},))}
    return changes.build_changes_report(res, hours=2, db_timezone="Asia/Shanghai")


def test_recent_restart_uses_the_db_now(monkeypatch):
    db_now = dt.datetime(2026, 3, 1, 17, 45, 0)                      # 库钟点,与本机钟错开好几个小时
    assert _report("2026-03-01 16:30:00", db_now, monkeypatch).restarted_within_window is True
    assert _report("2026-03-01 14:30:00", db_now, monkeypatch).restarted_within_window is False
    assert _report("2026-03-01 18:30:00", db_now, monkeypatch).restarted_within_window is False
