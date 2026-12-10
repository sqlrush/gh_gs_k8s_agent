"""库钟点统一来源(common/dbclock.py + 建档时测偏移)。

报告里的「检查于 / 检查时间 / 采集时间」、台账文件名原先取容器本机时间,容器与库不在同一时区时模型会把时段算错。钉住:
  1. 建档时用 env.version_probe 的 db_now 与本机 UTC 算偏移,按 15 分钟取整,连同测量时刻记进档案;不新增调用;
  2. 复用缓存时偏移在 MAX_AGE 内不重测(不多调);旧档案没有偏移、或超过 MAX_AGE 时随指纹重测,「复用缓存」判定不变;
     重测失败保留原偏移;没取到 db_now 也记下尝试时刻,不在每次登录反复重测;
  3. db_now():档案里有偏移 → 本机 UTC + 偏移,口径「数据库时间」;没有 → 本机时间,口径「本机时间」,不报错;
     instance 可以是 None(本次会话)、档案、连接、档案键;
  4. now_text / file_stamp 的格式;档案往返保留偏移。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import config, dbclock  # noqa: E402
from common.config import Connection  # noqa: E402
from common.env_profile import collector, schema, store  # noqa: E402

UTC = dt.datetime(2026, 1, 5, 12, 0, 0)


def _fp():
    return {"version": "PostgreSQL 9.2.4 (openGauss 7.0.0-RC3 build x)", "start_time": "2026-01-01 00:00:00",
            "in_recovery": "0", "nondefault_guc_cnt": "1", "guc_md5": "m1", "stats_reset": ""}


class _Runner:
    def __init__(self, db_now="2026-01-05 20:00:04", fail_probe=False):
        self.db_now, self.fail_probe, self.calls = db_now, fail_probe, []

    def run(self, script, values=None):
        self.calls.append(script)
        if script == "env.fingerprint":
            return [_fp()]
        if script == "env.version_probe":
            if self.fail_probe:
                from common.grmp.errors import QueryError
                raise QueryError("ERROR: timeout")
            return [{"item": "db_now", "val": self.db_now}, {"item": "in_recovery", "val": "0"}]
        return []


def _conn():
    return Connection(name="inst", type="gaussdb", host="127.0.0.1", port=1, database="postgres", user="u")


def _env(tmp_path, monkeypatch, utc=UTC):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setattr(dbclock, "utc_now", lambda: utc)


def _profile(offset_min=None, measured="2026-01-05T12:00:00Z"):
    return schema.EnvProfile(instance_key="k", db_clock=schema.DbClock(offset_min=offset_min, measured_utc=measured))


# ---------------------------------------------------------------- 测偏移

def test_measure_rounds_to_quarter_hours():
    assert dbclock.measure("2026-01-05 20:00:04", UTC).offset_min == 480
    assert dbclock.measure("2026-01-05 19:59:51.734", UTC).offset_min == 480
    assert dbclock.measure("2026-01-05 07:00:02", UTC).offset_min == -300
    assert dbclock.measure("2026-01-05 17:45:09", UTC).offset_min == 345
    assert dbclock.measure("2026-01-05 12:00:01", UTC).offset_min == 0
    assert dbclock.measure("2026-01-05 20:00:04", UTC).measured_utc == "2026-01-05T12:00:00Z"


def test_measure_unparseable_keeps_attempt_time_only():
    clock = dbclock.measure("", UTC)
    assert clock.offset_min is None and clock.measured_utc == "2026-01-05T12:00:00Z"
    assert dbclock.offset_of(clock) is None


def test_needs_refresh_rules():
    assert dbclock.needs_refresh(None) is True
    assert dbclock.needs_refresh(schema.DbClock()) is True
    fresh = dbclock.measure("2026-01-05 20:00:04", UTC)
    assert dbclock.needs_refresh(fresh, UTC + dt.timedelta(hours=23)) is False
    assert dbclock.needs_refresh(fresh, UTC + dt.timedelta(hours=25)) is True
    assert dbclock.needs_refresh(dbclock.measure("bad", UTC), UTC + dt.timedelta(hours=1)) is False


def test_clock_round_trips_through_profile_dict():
    prof = _profile(offset_min=480)
    back = schema.EnvProfile.from_dict(prof.to_dict())
    assert back.db_clock == prof.db_clock
    assert schema.EnvProfile.from_dict({}).db_clock == schema.DbClock()
    assert schema.DbClock.from_dict({"offset_min": "x", "measured_utc": "t"}).offset_min is None


# ---------------------------------------------------------------- 读库钟点

def test_db_now_uses_offset_and_says_database_time():
    at, basis = dbclock.db_now(_profile(offset_min=480), utc=dt.datetime(2026, 1, 6, 1, 2, 3, 999))
    assert (at, basis) == (dt.datetime(2026, 1, 6, 9, 2, 3), dbclock.LABEL_DB)


def test_db_now_falls_back_to_local_time_without_offset():
    at, basis = dbclock.db_now(_profile(offset_min=None))
    assert basis == dbclock.LABEL_LOCAL and abs((at - dt.datetime.now()).total_seconds()) < 5


def test_db_now_reads_profile_by_key_connection_and_session(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    key = store.instance_key_for(_conn())
    store.save_profile(schema.EnvProfile(instance_key=key, db_clock=schema.DbClock(480, "2026-01-05T12:00:00Z")))
    want = (dt.datetime(2026, 1, 5, 20, 0, 0), dbclock.LABEL_DB)
    assert dbclock.db_now(key) == want and dbclock.db_now(_conn()) == want
    monkeypatch.setattr(config, "resolve", lambda name=None: _conn())
    assert dbclock.db_now() == want
    assert dbclock.now_text() == "2026-01-05 20:00:00（数据库时间）"
    assert dbclock.file_stamp() == "20260105-200000"


def test_db_now_without_session_or_profile_does_not_raise(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)

    def not_logged_in(name=None):
        raise config.ConfigError("not logged in")
    monkeypatch.setattr(config, "resolve", not_logged_in)
    assert dbclock.db_now()[1] == dbclock.LABEL_LOCAL
    assert dbclock.db_now("no-such-key")[1] == dbclock.LABEL_LOCAL
    assert dbclock.db_now("")[1] == dbclock.LABEL_LOCAL
    assert dbclock.now_text().endswith("（本机时间）")


# ---------------------------------------------------------------- 建档与复用

def test_fresh_profile_records_offset_without_extra_calls(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    runner = _Runner()
    profile, reused = collector.build_or_reuse_profile(runner, _conn())
    assert reused is False and runner.calls.count("env.version_probe") == 1
    assert profile.db_clock == schema.DbClock(480, "2026-01-05T12:00:00Z")


def test_reuse_within_max_age_does_not_remeasure(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    collector.build_or_reuse_profile(_Runner(), _conn())
    monkeypatch.setattr(dbclock, "utc_now", lambda: UTC + dt.timedelta(hours=3))
    again = _Runner()
    profile, reused = collector.build_or_reuse_profile(again, _conn())
    assert reused is True and "env.version_probe" not in again.calls
    assert profile.db_clock.offset_min == 480


def test_reuse_after_max_age_remeasures_and_keeps_reuse_flag(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    collector.build_or_reuse_profile(_Runner(), _conn())
    later = UTC + dt.timedelta(days=2)
    monkeypatch.setattr(dbclock, "utc_now", lambda: later)
    again = _Runner(db_now="2026-01-07 13:00:02")       # 库时区改了:+1 小时
    profile, reused = collector.build_or_reuse_profile(again, _conn())
    assert reused is True and "env.version_probe" in again.calls
    assert profile.db_clock == schema.DbClock(60, "2026-01-07T12:00:00Z")
    assert store.load_profile(store.instance_key_for(_conn())).db_clock.offset_min == 60


def test_failed_remeasure_keeps_old_offset(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    collector.build_or_reuse_profile(_Runner(), _conn())
    monkeypatch.setattr(dbclock, "utc_now", lambda: UTC + dt.timedelta(days=2))
    profile, _ = collector.build_or_reuse_profile(_Runner(fail_probe=True), _conn())
    assert profile.db_clock == schema.DbClock(480, "2026-01-05T12:00:00Z")


def test_old_profile_without_clock_is_measured_on_reuse(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    first, _ = collector.build_or_reuse_profile(_Runner(), _conn())
    from dataclasses import replace
    store.save_profile(replace(first, db_clock=schema.DbClock()))
    again = _Runner()
    profile, reused = collector.build_or_reuse_profile(again, _conn())
    assert reused is True and "env.version_probe" in again.calls and profile.db_clock.offset_min == 480
