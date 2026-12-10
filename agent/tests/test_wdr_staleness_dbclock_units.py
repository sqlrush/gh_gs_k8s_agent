"""WDR「给智能体的下一步」:判断快照新不新鲜用库的钟点(common/dbclock),不用容器本机时间。

快照时刻是库的钟点。原先拿容器本机时间去减:库钟比容器慢时把刚打的快照判成旧的、撤掉只反映此刻的检查;
库钟比容器快时算出负数被截成 0,隔了几小时的窗口也当成刚结束。现在按登录时记下的偏移推库的此刻
(不新增中间件调用);没记下偏移时退回本机时钟。时刻、偏移都是虚构的。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"
for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "followup", "wdr",
           "wdr_topsql", "wdr_degrade"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import common                                            # noqa: E402
from common import dbclock                              # noqa: E402
from common.env_profile.schema import DbClock            # noqa: E402
import followup                                          # noqa: E402
import wdr                                               # noqa: E402

_UTC = dt.datetime(2030, 3, 2, 0, 30, 0)                 # 本机此刻(UTC)
_FMT = "%Y-%m-%d %H:%M:%S"


def _use_offset(monkeypatch, offset_min):
    profile = SimpleNamespace(db_clock=DbClock(offset_min=offset_min, measured_utc="2030-03-02T00:00:00Z"))
    monkeypatch.setattr(common.config, "resolve", lambda name=None: profile)
    monkeypatch.setattr(dbclock, "utc_now", lambda: _UTC)


@pytest.mark.parametrize("offset_min", [9 * 60 + 45, 0, -3 * 60])
def test_db_now_follows_the_recorded_offset(monkeypatch, offset_min):
    _use_offset(monkeypatch, offset_min)
    assert wdr.db_now("") == _UTC + dt.timedelta(minutes=offset_min)


@pytest.mark.parametrize("offset_min", [9 * 60 + 45, 0, -3 * 60])
def test_a_snapshot_ten_minutes_old_by_the_db_clock_is_ten_minutes_old(monkeypatch, offset_min):
    _use_offset(monkeypatch, offset_min)
    end_ts = (_UTC + dt.timedelta(minutes=offset_min - 10)).strftime(_FMT)
    stale = followup.staleness_s(end_ts, wdr.db_now(""))
    assert stale == pytest.approx(600) and stale <= followup.STALE_AFTER_S


@pytest.mark.parametrize("offset_min", [9 * 60 + 45, -3 * 60])
def test_a_snapshot_hours_old_by_the_db_clock_is_not_clamped_to_fresh(monkeypatch, offset_min):
    _use_offset(monkeypatch, offset_min)
    end_ts = (_UTC + dt.timedelta(minutes=offset_min) - dt.timedelta(hours=2)).strftime(_FMT)
    assert followup.staleness_s(end_ts, wdr.db_now("")) == pytest.approx(7200)


def test_no_recorded_offset_falls_back_to_the_local_clock(monkeypatch):
    _use_offset(monkeypatch, None)
    assert wdr.db_now("") is None
    before = dt.datetime.now()
    end_ts = (before - dt.timedelta(minutes=5)).strftime(_FMT)
    assert followup.staleness_s(end_ts, wdr.db_now("")) == pytest.approx(300, abs=5)


def test_an_unresolvable_connection_falls_back_too(monkeypatch):
    def _raise(name=None):
        raise common.ConfigError("没有登录")
    monkeypatch.setattr(common.config, "resolve", _raise)
    assert wdr.db_now("") is None
