"""题述里相对此刻的说法 → 所问时段(common/triage/reltime.py,1.6.1)。

机制:模型自己换算「大约 N 小时 M 分钟前」时会按容器时区算错(时段落到别的时刻,首诊判覆盖不到就收口);
首诊按数据库所在时区自己换算,命令行也接受 85m-ago。还在持续的现象不取时段(时段模式会跳过此刻的会话采样)。
"""
import datetime as dt
import pathlib
import sys
import time

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.triage import assessment, reltime  # noqa: E402

NOW = dt.datetime(2026, 3, 1, 10, 30, 0)


@pytest.mark.parametrize("query, want", [
    ("大约 1 小时 17 分钟前报了一批内存不足，一分钟左右后自己好了", ("2026-03-01 09:03:00", "2026-03-01 09:23:00")),
    ("40 分钟前有一阵很慢，后来好了", ("2026-03-01 09:40:00", "2026-03-01 10:00:00")),
    ("半小时前报错了", ("2026-03-01 09:50:00", "2026-03-01 10:10:00")),
    ("两小时前出过一次故障", ("2026-03-01 08:20:00", "2026-03-01 08:40:00")),
    ("一个多小时前出过一次故障", ("2026-03-01 09:00:00", "2026-03-01 10:00:00")),
    ("5 分钟前报错", ("2026-03-01 10:15:00", "2026-03-01 10:30:00")),          # 终点不晚于此刻
])
def test_relative_phrases_become_a_window_around_that_moment(query, want):
    assert reltime.ago_window(query, NOW) == want


@pytest.mark.parametrize("query", [
    "10 分钟前开始变慢",                                  # 开始了、没说恢复:问的是此刻
    "20 分钟前报错，现在还慢",
    "1 小时前和 10 分钟前各报过一次",                       # 两处相对说法,不猜
    "查询变慢",
])
def test_ongoing_or_ambiguous_phrases_give_no_window(query):
    assert reltime.ago_window(query, NOW) == ("", "")


def test_started_but_recovered_is_a_past_window():
    assert reltime.ago_window("30 分钟前开始报错，几分钟后恢复了", NOW) == ("2026-03-01 09:50:00", "2026-03-01 10:10:00")


def test_relative_window_uses_the_database_timezone():
    now = dt.datetime(2026, 3, 1, 2, 30, tzinfo=dt.timezone.utc)                     # 东八区 10:30
    q = "大约 1 小时 17 分钟前报了一批内存不足，当时是什么原因"
    assert assessment.relative_window(q, "Asia/Shanghai", now) == ("2026-03-01 09:03:00", "2026-03-01 09:23:00")
    assert assessment.relative_window(q, "UTC", now) == ("2026-03-01 01:03:00", "2026-03-01 01:23:00")


def test_explicit_clock_ranges_still_win():
    now = dt.datetime(2025, 8, 12, 20, tzinfo=dt.timezone.utc)
    assert assessment.relative_window("昨晚 22:00 到 22:30 为什么突然变慢？", "UTC", now) == (
        "2025-08-11 22:00:00", "2025-08-11 22:30:00")


def test_command_line_relative_times_follow_the_database_timezone():
    now = dt.datetime(2026, 3, 1, 2, 30, tzinfo=dt.timezone.utc)
    assert reltime.absolute_times("85m-ago", "70m-ago", "Asia/Shanghai", now) == (
        "2026-03-01 09:05:00", "2026-03-01 09:20:00")
    assert reltime.absolute_times("2h-ago", "now", "UTC", now) == ("2026-03-01 00:30:00", "2026-03-01 02:30:00")
    assert reltime.absolute_times("2026-03-01 09:00", "", "UTC", now) == ("2026-03-01 09:00", "")
    with pytest.raises(ValueError, match="--begin-time"):
        reltime.absolute_times("85x-ago", "", "UTC", now)


@pytest.mark.parametrize("query", ["昨天有没有长事务？", "昨日超过 5 分钟的事务", "查昨天全天长事务", "长事务昨天有几次"])
def test_previous_day_transaction_window(query):
    assert assessment.relative_window(query, "Asia/Shanghai", NOW) == (
        "2026-02-28 00:00:00", "2026-03-01 00:00:00")


@pytest.mark.parametrize("query", ["长事务和昨天比呢", "昨天和今天的长事务相比", "昨天上午有长事务吗",
                                   "昨天发布后一直有长事务", "昨天 13:30 有长事务吗", "昨日开始至今的长事务"])
def test_previous_day_does_not_override_a_different_time_request(query):
    assert assessment.relative_window(query, "Asia/Shanghai", NOW) != (
        "2026-02-28 00:00:00", "2026-03-01 00:00:00")


@pytest.fixture
def host_tz(monkeypatch):
    """临时换本机时区(TZ + time.tzset),测完还原。"""
    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("host", ["America/Los_Angeles", "Asia/Shanghai", "UTC"])
def test_a_naive_now_is_read_as_the_database_clock_whatever_the_host_timezone(host_tz, host):
    """v1.7.7 复现:调用方给的不带时区的「此刻」就是库所在时区的钟点。原先按本机时区解释(astimezone),
    本机是太平洋时间时「昨天」整整错了一天(执行器上 test_previous_day_transaction_window 4 个用例变红)。"""
    host_tz(host)
    assert reltime.local_now("Asia/Shanghai", NOW) == NOW
    assert assessment.relative_window("昨天有没有长事务？", "Asia/Shanghai", NOW) == (
        "2026-02-28 00:00:00", "2026-03-01 00:00:00")
    assert reltime.absolute_times("85m-ago", "now", "Asia/Shanghai", NOW) == ("2026-03-01 09:05:00", "2026-03-01 10:30:00")
    aware = dt.datetime(2026, 3, 1, 2, 30, tzinfo=dt.timezone.utc)          # 带时区的照旧换到库时区
    assert reltime.local_now("Asia/Shanghai", aware) == dt.datetime(2026, 3, 1, 10, 30)
