"""首诊换算相对此刻的说法时,「此刻」取库的钟点(common/triage/reltime.local_now + common/dbclock)。

机制:local_now 原先只取容器本机钟。容器钟与库钟对不齐时(时区不同、两边的钟有偏差或整体错开),
「N 小时前」「<N>m-ago」「now」换出来的时段整段落在别的时刻。现在本机钟加上「库钟 − 本机钟」的差:
差 = 登录建档时测得的库钟偏移(库钟点 − 本机 UTC,含时区)− 库时区此刻的 UTC 偏移。钉住:
  1. 有偏移时按库的钟点换算(含 <N>m-ago、now 与题述里的「N 小时 M 分钟前」);
  2. 库钟与本机钟一致(偏移正好等于时区偏移)时,结果与只用本机钟完全相同,连秒都不差;
  3. 没登录、没有档案、档案里没有偏移时退回本机钟,不报错;
  4. 调用方给了 now 时按它算,不再校正;
  5. 首诊另外两处取「此刻」的地方(锁等待「刚才 / 几分钟前」取最近十分钟、「昨天 / 今天 / 前天 HH:MM 到 HH:MM」取日期)
     也按库钟点,库钟与本机钟跨日时日期跟库走。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common import config, dbclock  # noqa: E402
from common import timeline as tl  # noqa: E402
from common.config import Connection  # noqa: E402
from common.env_profile import schema, store  # noqa: E402
from common.triage import assessment, reltime  # noqa: E402

TZ = "Asia/Shanghai"
CONTAINER_UTC = dt.datetime(2026, 3, 1, 2, 0, 0, tzinfo=dt.timezone.utc)


def _conn():
    return Connection(name="inst", type="gaussdb", host="127.0.0.1", port=1, database="postgres", user="u")


def _session(tmp_path, monkeypatch, offset_min, container=CONTAINER_UTC):
    """本次会话那台的档案记下 offset_min(None = 没测到;"absent" = 没有档案);容器本机钟固定为 container。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setattr(config, "resolve", lambda name=None: _conn())
    monkeypatch.setattr(reltime, "_container_now", lambda zone: container.astimezone(zone))
    if offset_min != "absent":
        key = store.instance_key_for(_conn())
        clock = schema.DbClock(offset_min=offset_min, measured_utc="2026-03-01T01:00:00Z")
        assert store.save_profile(schema.EnvProfile(instance_key=key, db_clock=clock)) is not None


def _container_only(db_timezone, container=CONTAINER_UTC):
    """原来的算法:只用本机钟。"""
    zone = tl.resolve_tz(db_timezone)
    return container.astimezone(zone).replace(tzinfo=None, microsecond=0)


# ---------------------------------------------------------------- 1. 有偏移:按库的钟点换算
def test_shifted_db_clock_moves_now_and_minutes_ago(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45)   # 库钟 = 本机 UTC + 9h45m
    assert reltime.local_now(TZ) == dt.datetime(2026, 3, 1, 11, 45, 0)
    assert reltime.absolute_times("1130m-ago", "now", TZ) == ("2026-02-28 16:55:00", "2026-03-01 11:45:00")
    assert reltime.absolute_times("1130m-ago", "1100m-ago", TZ) == ("2026-02-28 16:55:00", "2026-02-28 17:25:00")


def test_shifted_db_clock_applies_to_phrases_in_the_question(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45)
    query = "大约 18 小时 50 分钟前出现过一阵报错，几分钟后恢复了"
    assert assessment.relative_window(query, TZ) == ("2026-02-28 16:45:00", "2026-02-28 17:05:00")
    assert assessment.relative_window("大约 3 小时前到 2 小时前一直很慢，后来好了", TZ) == (
        "2026-03-01 08:45:00", "2026-03-01 09:45:00")


def test_offset_includes_the_zone_whatever_db_timezone_says(tmp_path, monkeypatch):
    """偏移是库钟点 − 本机 UTC,已经含库所在时区;db_timezone 认不准时结果也落在库钟上。"""
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45)
    for zone in (TZ, "UTC", "+08:00"):
        assert reltime.local_now(zone) == dt.datetime(2026, 3, 1, 11, 45, 0)


# ---------------------------------------------------------------- 2. 两边钟一致:与原来完全相同
@pytest.mark.parametrize("db_timezone, offset_min", [(TZ, 480), ("UTC", 0), ("+05:30", 330)])
@pytest.mark.parametrize("container", [CONTAINER_UTC,
                                       dt.datetime(2026, 3, 1, 2, 0, 59, 999999, tzinfo=dt.timezone.utc),
                                       dt.datetime(2026, 12, 31, 23, 59, 59, 500000, tzinfo=dt.timezone.utc)])
def test_aligned_clocks_give_exactly_the_old_result(tmp_path, monkeypatch, db_timezone, offset_min, container):
    _session(tmp_path, monkeypatch, offset_min=offset_min, container=container)
    old = _container_only(db_timezone, container)
    assert reltime.local_now(db_timezone) == old
    want_begin = (old - dt.timedelta(minutes=1130)).strftime(reltime.FMT)
    assert reltime.absolute_times("1130m-ago", "now", db_timezone) == (want_begin, old.strftime(reltime.FMT))


# ---------------------------------------------------------------- 3. 没有偏移:退回本机钟
@pytest.mark.parametrize("offset_min", [None, "absent"])
def test_without_offset_falls_back_to_container_clock(tmp_path, monkeypatch, offset_min):
    _session(tmp_path, monkeypatch, offset_min=offset_min)
    assert reltime.local_now(TZ) == _container_only(TZ) == dt.datetime(2026, 3, 1, 10, 0, 0)


def test_not_logged_in_falls_back_without_raising(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45)

    def not_logged_in(name=None):
        raise config.ConfigError("not logged in")
    monkeypatch.setattr(config, "resolve", not_logged_in)
    assert reltime.local_now(TZ) == dt.datetime(2026, 3, 1, 10, 0, 0)
    assert reltime.absolute_times("now", "", TZ) == ("2026-03-01 10:00:00", "")


def test_real_container_clock_without_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setattr(dbclock, "profile_for", lambda instance=None: None)
    zone = tl.resolve_tz(TZ)
    got = reltime.local_now(TZ)
    assert abs((got - dt.datetime.now(zone).replace(tzinfo=None)).total_seconds()) < 5


# ---------------------------------------------------------------- 4. 调用方给了 now:不再校正
def test_explicit_now_is_used_as_is(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45)
    given = dt.datetime(2026, 3, 1, 2, 0, 0, tzinfo=dt.timezone.utc)
    assert reltime.local_now(TZ, given) == dt.datetime(2026, 3, 1, 10, 0, 0)
    assert reltime.absolute_times("30m-ago", "now", TZ, given) == ("2026-03-01 09:30:00", "2026-03-01 10:00:00")


def test_offset_for_reads_the_session_profile(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=585)
    assert dbclock.offset_for() == dt.timedelta(minutes=585)
    assert dbclock.offset_for(_conn()) == dt.timedelta(minutes=585)
    assert dbclock.offset_for("no-such-key") is None


# ---------------------------------------------------------------- 5. assessment 里另外两处「此刻」也走库钟点(跨日)
LATE_EVENING = dt.datetime(2026, 3, 1, 15, 30, 0, tzinfo=dt.timezone.utc)    # 本机东八区 03-01 23:30
AFTER_MIDNIGHT = dt.datetime(2026, 3, 1, 16, 30, 0, tzinfo=dt.timezone.utc)  # 本机东八区 03-02 00:30


def test_just_now_lock_wait_uses_db_clock_across_midnight(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45, container=LATE_EVENING)   # 库钟 03-02 01:15
    assert assessment.relative_window("刚才有一阵锁等待，现在好了", TZ) == (
        "2026-03-02 01:05:00", "2026-03-02 01:15:00")


@pytest.mark.parametrize("query, want", [
    ("昨天 15:08 到 15:21 一直很慢", ("2026-03-01 15:08:00", "2026-03-01 15:21:00")),
    ("今天 00:30 到 01:00 报错", ("2026-03-02 00:30:00", "2026-03-02 01:00:00")),
    ("前天 09:00 到 09:30 报错", ("2026-02-28 09:00:00", "2026-02-28 09:30:00")),
])
def test_day_words_follow_db_date_when_db_is_past_midnight(tmp_path, monkeypatch, query, want):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45, container=LATE_EVENING)   # 本机 03-01,库 03-02
    assert assessment.relative_window(query, TZ) == want


def test_day_words_follow_db_date_when_container_is_past_midnight(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=7 * 60, container=AFTER_MIDNIGHT)       # 本机 03-02,库 03-01 23:30
    assert assessment.relative_window("昨天 10:00 到 11:00 很慢", TZ) == ("2026-02-28 10:00:00", "2026-02-28 11:00:00")
    assert assessment.relative_window("刚才锁等待很多", TZ) == ("2026-03-01 23:20:00", "2026-03-01 23:30:00")


@pytest.mark.parametrize("offset_min", [480, None, "absent"])
@pytest.mark.parametrize("container", [LATE_EVENING, AFTER_MIDNIGHT])
def test_assessment_branches_unchanged_when_clocks_agree_or_no_offset(tmp_path, monkeypatch, offset_min, container):
    _session(tmp_path, monkeypatch, offset_min=offset_min, container=container)
    old_now = _container_only(TZ, container)
    want_lock = (str(old_now - dt.timedelta(minutes=10)), str(old_now))
    assert assessment.relative_window("刚才有一阵锁等待，现在好了", TZ) == want_lock
    yesterday = old_now.date() - dt.timedelta(days=1)
    assert assessment.relative_window("昨天 15:08 到 15:21 一直很慢", TZ) == (
        "%s 15:08:00" % yesterday, "%s 15:21:00" % yesterday)


def test_assessment_explicit_now_is_used_as_is(tmp_path, monkeypatch):
    _session(tmp_path, monkeypatch, offset_min=9 * 60 + 45, container=LATE_EVENING)
    assert assessment.relative_window("刚才锁等待很多", TZ, LATE_EVENING) == ("2026-03-01 23:20:00", "2026-03-01 23:30:00")
    assert assessment.relative_window("昨天 10:00 到 11:00 很慢", TZ, LATE_EVENING) == (
        "2026-02-28 10:00:00", "2026-02-28 11:00:00")
