"""管控 API 时间换算(common/mgmt/clock.py)与时间窗(window.py):毫秒时间戳、带时区 ISO 串两种形式都换成数据库时钟,
含跨零点;反方向给平台的毫秒数 / ISO-Z / UTC 日期;时间窗缺省、截断、写法错误。"""
from __future__ import annotations

import datetime as dt

import pytest

from common.env_profile.schema import DbClock
from common.mgmt import clock as C
from common.mgmt import window as W

EAST8 = C.Clock(dt.timedelta(hours=8))
UTC = C.Clock(dt.timedelta(0))
WEST5 = C.Clock(dt.timedelta(hours=-5))
# 2026-12-11T01:45:12Z
MS = 1796953512000


def test_ms_to_db_and_back():
    assert C.ms_to_db(MS, EAST8) == "2026-12-11 09:45:12"
    assert C.ms_to_db(str(MS), UTC) == "2026-12-11 01:45:12"
    assert C.db_to_ms(dt.datetime(2026, 12, 11, 9, 45, 12), EAST8) == MS
    assert C.ms_to_db(12345, EAST8) is None and C.ms_to_db("abc", EAST8) is None


def test_ms_cross_midnight_both_directions():
    late_utc = 1797033600000 - 1000                      # 2026-12-11T23:59:59Z
    assert C.ms_to_db(late_utc, EAST8) == "2026-12-12 07:59:59", "UTC 当天深夜 = 东八区次日早上"
    early_utc = 1796947200000 + 1000                     # 2026-12-11T00:00:01Z
    assert C.ms_to_db(early_utc, WEST5) == "2026-12-10 19:00:01", "UTC 凌晨 = 西五区前一天晚上"


@pytest.mark.parametrize("text,want", [
    ("2026-12-11T01:45:12Z", "2026-12-11 09:45:12"),
    ("2026-12-11T01:45:12.86Z", "2026-12-11 09:45:12"),
    ("2026-12-11T09:45:12+08:00", "2026-12-11 09:45:12"),
    ("2026-12-11T09:45:12+0800", "2026-12-11 09:45:12"),
    ("2026-12-11T09:45:12+08", "2026-12-11 09:45:12"),
    ("2026-12-11T01:45:12+0000", "2026-12-11 09:45:12"),
    ("2026-12-10T20:45:12-05:00", "2026-12-11 09:45:12"),
    ("2026-12-11 01:45:12", "2026-12-11 09:45:12"),          # 不带时区:按 UTC(NAIVE_IS_UTC)
    ("2026-12-11T16:30:00Z", "2026-12-12 00:30:00"),         # 跨零点
    ("2026-12-11T23:59:59+08:00", "2026-12-11 23:59:59"),
])
def test_iso_forms_to_db(text, want):
    assert C.iso_to_db(text, EAST8) == want
    assert C.to_db(text, EAST8) == want


def test_naive_can_be_declared_db_local():
    assert C.iso_to_db("2026-12-11 09:45:12", EAST8, naive_utc=False) == "2026-12-11 09:45:12"


@pytest.mark.parametrize("value,want", [
    (MS, "2026-12-11 09:45:12"),
    (float(MS), "2026-12-11 09:45:12"),
    ({"time": MS}, "2026-12-11 09:45:12"),
    ({"timestamp": "2026-12-11T01:45:12Z", "zone": "UTC"}, "2026-12-11 09:45:12"),
    ({"only": MS}, "2026-12-11 09:45:12"),
    (None, None), (True, None), ("昨天", None), ({}, None), ("2026-13-40T00:00:00Z", None),
])
def test_to_db_dispatch(value, want):
    assert C.to_db(value, EAST8) == want


def test_seconds_only_when_asked():
    assert C.to_db(MS // 1000, EAST8) is None, "10 位数默认不当时间(可能是微秒耗时)"
    assert C.to_db(MS // 1000, EAST8, seconds=True) == "2026-12-11 09:45:12"


def test_looks_absolute_skips_durations():
    assert C.looks_absolute(MS) and C.looks_absolute("2026-12-11T01:45:12Z") and C.looks_absolute({"time": 1})
    assert not C.looks_absolute(360.06) and not C.looks_absolute("12.5") and not C.looks_absolute(True)


def test_db_to_platform_forms():
    at = dt.datetime(2026, 12, 11, 7, 30, 0)
    assert C.db_to_iso_utc(at, EAST8) == "2026-12-10T23:30:00Z"
    assert C.db_to_utc_date(at, EAST8) == "2026-12-10", "库钟早上 7:30 在 UTC 还是前一天"
    assert C.utc_dates(dt.datetime(2026, 12, 10, 7, 0), at, EAST8, 7) == ("2026-12-10", "2026-12-09")
    assert C.utc_dates(dt.datetime(2026, 11, 1), at, EAST8, 3) == ("2026-12-10", "2026-12-09", "2026-12-08")


def test_to_ms_keeps_sub_second_precision():
    assert C.to_ms(MS + 160) == MS + 160 and C.to_ms(str(MS)) == MS
    assert C.to_ms("2026-12-11T01:45:12.86Z") == MS + 860
    assert C.to_ms("2026-12-11T09:45:13.5+0800") == MS + 1500
    assert C.to_ms("2026-12-11 01:45:12") == MS, "不带时区按 UTC"
    assert C.to_ms(12345) is None and C.to_ms("昨天") is None and C.to_ms({"time": MS}) is None


def test_parse_db():
    assert C.parse_db("2026-12-11 09:45") == dt.datetime(2026, 12, 11, 9, 45)
    assert C.parse_db("2026-12-11T09:45:12") == dt.datetime(2026, 12, 11, 9, 45, 12)
    assert C.parse_db("2026-12-11T09:45:12Z") is None, "带时区的不是库钟文本"
    assert C.parse_db("2026-12-11") is None and C.parse_db(None) is None


def test_resolve_offset_from_various_inputs(monkeypatch):
    assert C.resolve(dt.timedelta(hours=8)) == C.Clock(dt.timedelta(hours=8), C.LABEL_DB)
    assert C.resolve(480).offset == dt.timedelta(hours=8)
    assert C.resolve("+05:30").offset == dt.timedelta(hours=5, minutes=30)
    assert C.resolve("UTC-3").offset == dt.timedelta(hours=-3)
    assert C.resolve(DbClock(offset_min=540, measured_utc="2026-12-11T00:00:00Z")).offset == dt.timedelta(hours=9)

    class _Profile:
        db_clock = DbClock(offset_min=60)
    assert C.resolve(_Profile()).offset == dt.timedelta(hours=1)
    unknown = C.resolve(DbClock(offset_min=None))
    assert unknown.basis == C.LABEL_LOCAL, "档案里没测到偏移:退回本机时区并标口径"
    monkeypatch.setattr(C, "_session_offset", lambda: dt.timedelta(hours=2))
    assert C.resolve(None) == C.Clock(dt.timedelta(hours=2), C.LABEL_DB)
    monkeypatch.setattr(C, "_session_offset", lambda: None)
    assert C.resolve(None).basis == C.LABEL_LOCAL


def test_clock_now_uses_offset():
    utc = dt.datetime(2026, 12, 11, 16, 30, 0)
    assert EAST8.now_text(utc) == "2026-12-12 00:30:00"


# ---------------------------------------------------------------- 时间窗

NOW = dt.datetime(2026, 12, 11, 10, 0, 0)


def test_window_defaults_and_note():
    w = W.make(EAST8, None, None, 24, None, now=NOW)
    assert (w.start_text, w.end_text) == ("2026-12-10 10:00:00", "2026-12-11 10:00:00")
    assert "未给起点" in w.note
    w2 = W.make(EAST8, "2026-12-11 09:00", "2026-12-11 09:30:00", 24, 24, now=NOW)
    assert (w2.start_text, w2.end_text, w2.note) == ("2026-12-11 09:00:00", "2026-12-11 09:30:00", "")


def test_window_clamped_to_registered_max():
    w = W.make(EAST8, "2026-12-09 10:00:00", "2026-12-11 10:00:00", 1, 24, now=NOW)
    assert (w.start_text, w.end_text) == ("2026-12-10 10:00:00", "2026-12-11 10:00:00")
    assert "48 小时" in w.note and "上限 24 小时" in w.note and "2026-12-10 10:00:00" in w.note


@pytest.mark.parametrize("start,end,why", [
    ("2026-12-11 11:00:00", "2026-12-11 10:00:00", "晚于终点"),
    ("昨天上午", None, "看不懂"),
    (None, "2026-12-11T10:00:00Z", "看不懂"),
])
def test_window_errors(start, end, why):
    with pytest.raises(W.WindowError, match=why):
        W.make(EAST8, start, end, 1, 24, now=NOW)


def test_window_contains_and_overlaps():
    w = W.make(EAST8, "2026-12-11 09:00:00", "2026-12-11 10:00:00", 1, None, now=NOW)
    assert w.contains("2026-12-11 09:00:00") and w.contains("2026-12-11 10:00:00")
    assert not w.contains("2026-12-11 10:00:01") and not w.contains(None)
    assert w.overlaps("2026-12-11 08:00:00", "2026-12-11 09:10:00")
    assert w.overlaps(None, "2026-12-11 09:10:00") and not w.overlaps(None, None)
    assert not w.overlaps("2026-12-11 07:00:00", "2026-12-11 08:00:00")
