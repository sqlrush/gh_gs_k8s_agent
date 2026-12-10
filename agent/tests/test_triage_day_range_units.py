"""「昨天 / 今天 / 前天 HH:MM 到 HH:MM」的两种写法(common/triage/reltime.day_ranges / day_window,assessment.relative_window)。

复测里两种常见说法没认出来,首诊落成 now ~ now:
  1. 日期词和钟点之间夹了时段词:「昨天下午 15:08 到 15:21 之间」;写成 12 小时制「下午 3:08」时要换到 24 小时制;
  2. 一句里有两个日期词:「昨晚上线了一个版本,今天 08:00 到 09:20 库明显变慢了」—— 「昨晚」说的是变更,
     故障时段是紧挨着钟点区间的「今天」。
钉住这两种写法,原有写法与「说不准就不取」的情况不变。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.triage import assessment, reltime  # noqa: E402

TZ = "Asia/Shanghai"
NOW = dt.datetime(2026, 3, 1, 2, 30, 0, tzinfo=dt.timezone.utc)      # 库此刻:东八区 03-01 10:30


def _window(query):
    return assessment.relative_window(query, TZ, NOW)


@pytest.mark.parametrize("query, want", [
    ("昨天下午 15:08 到 15:21 之间所有查询都慢了", ("2026-02-28 15:08:00", "2026-02-28 15:21:00")),
    ("昨天下午 3:08 到 3:21 所有查询都慢了", ("2026-02-28 15:08:00", "2026-02-28 15:21:00")),
    ("昨天下午3:08到下午3:21很慢", ("2026-02-28 15:08:00", "2026-02-28 15:21:00")),
    ("昨天晚上 9:00 到 10:30 报错", ("2026-02-28 21:00:00", "2026-02-28 22:30:00")),
    ("今天上午 9:00 到 9:20 很慢", ("2026-03-01 09:00:00", "2026-03-01 09:20:00")),
    ("今天凌晨 2:00 到 3:00 很慢", ("2026-03-01 02:00:00", "2026-03-01 03:00:00")),
    ("今天中午 12:30 到 1:10 很慢", ("2026-03-01 12:30:00", "2026-03-01 13:10:00")),
    ("前天傍晚 5:40 到 6:05 很慢", ("2026-02-27 17:40:00", "2026-02-27 18:05:00")),
])
def test_period_words_between_day_and_clock(query, want):
    assert _window(query) == want


@pytest.mark.parametrize("query, want", [
    ("昨晚上线了一个版本，今天 08:00 到 09:20 库明显变慢了", ("2026-03-01 08:00:00", "2026-03-01 09:20:00")),
    ("前天改了参数，昨天 14:00 到 15:00 一直很慢", ("2026-02-28 14:00:00", "2026-02-28 15:00:00")),
    ("昨天发布后今天上午 9:10 到 9:40 报错", ("2026-03-01 09:10:00", "2026-03-01 09:40:00")),
])
def test_two_day_words_take_the_one_next_to_the_clock_range(query, want):
    assert _window(query) == want


@pytest.mark.parametrize("query, want", [
    ("昨天 15:08 到 15:21 一直很慢", ("2026-02-28 15:08:00", "2026-02-28 15:21:00")),
    ("今天 00:30 到 01:00 报错", ("2026-03-01 00:30:00", "2026-03-01 01:00:00")),
])
def test_plain_form_unchanged(query, want):
    assert _window(query) == want


@pytest.mark.parametrize("query", [
    "昨天 10:00 到 11:00 和今天 10:00 到 11:00 都慢",       # 两处区间:说不准
    "昨天下午 3:30 到 3:10 很慢",                             # 起不早于止
    "今天 08:00 到 09:20 慢了，10:30 又慢了一次",              # 另有钟点:说不准
    "昨天下午很慢",                                           # 没有钟点区间
])
def test_ambiguous_or_incomplete_still_gives_no_window(query):
    assert _window(query) == ("", "")


def test_day_window_unit():
    match = reltime.day_ranges("昨天下午 3:08 到 3:21")[0]
    assert reltime.day_window(match, dt.datetime(2026, 3, 1, 10, 30)) == ("2026-02-28 15:08:00", "2026-02-28 15:21:00")
    assert len(reltime.day_ranges("昨晚上线，今天 8:00 到 9:20 慢")) == 1
    assert reltime.day_ranges("下午 3:08 到 3:21") == []       # 没有日期词不取(与原来相同)
