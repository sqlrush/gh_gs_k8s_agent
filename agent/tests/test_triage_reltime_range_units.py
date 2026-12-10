"""相对时段的两种新写法(common/triage/reltime.py,1.6.1-r2)。

机制:「大约 A 前到 B 前」两头都相对此刻,原先因一句里有两处相对说法而放弃、评估窗口落成此刻;「N 个半小时前」原先只认出
后半截的「半小时」。相对说法落在「上线 / 发布」这类变更事件的分句里、又没说已恢复时,说的是变更时刻,故障在此刻。
"""
import datetime as dt
import pathlib
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.triage import assessment, reltime  # noqa: E402

NOW = dt.datetime(2026, 3, 1, 10, 30, 0)


@pytest.mark.parametrize("query, want", [
    ("大约 3 小时 20 分钟前到 3 小时 5 分钟前所有查询都慢了", ("2026-03-01 07:10:00", "2026-03-01 07:25:00")),
    ("2 小时前到 1 小时前 IO 很高", ("2026-03-01 08:30:00", "2026-03-01 09:30:00")),
    ("从 90 分钟前至 60 分钟前一直报超时", ("2026-03-01 09:00:00", "2026-03-01 09:30:00")),
    ("40 分钟到 25 分钟前那一阵很慢", ("2026-03-01 09:50:00", "2026-03-01 10:05:00")),
    ("1 小时前到 2 小时前很慢", ("2026-03-01 08:30:00", "2026-03-01 09:30:00")),       # 两头写反也按远近排
])
def test_relative_range_becomes_that_span(query, want):
    assert reltime.range_window(query, NOW) == want
    assert reltime.ago_window(query, NOW) == want


def test_relative_range_wins_over_a_coarse_day_word():
    now = dt.datetime(2026, 3, 1, 2, 30, tzinfo=dt.timezone.utc)                     # 东八区 10:30
    q = "昨天下午有十来分钟(大约 20 小时 50 分钟前到 20 小时 40 分钟前)所有查询都慢了,是什么原因?"
    assert assessment.relative_window(q, "Asia/Shanghai", now) == ("2026-02-28 13:40:00", "2026-02-28 13:50:00")


@pytest.mark.parametrize("query, want", [
    ("大约 3 个半小时前报错了,后来好了", ("2026-03-01 06:50:00", "2026-03-01 07:10:00")),
    ("两个半小时前出过一次故障", ("2026-03-01 07:50:00", "2026-03-01 08:10:00")),
    ("半小时前报错了", ("2026-03-01 09:50:00", "2026-03-01 10:10:00")),             # 原写法不变
])
def test_n_and_a_half_hours(query, want):
    assert reltime.ago_window(query, NOW) == want


@pytest.mark.parametrize("query", [
    "昨晚上线了一个版本(大约 5 个半小时前),今天库明显变慢了,要不要回滚?",
    "大约 3 小时前发布了新版本,之后一直很慢",
    "2 小时前做了参数变更,现在很卡",
])
def test_relative_moment_of_a_change_is_not_the_fault_window(query):
    assert reltime.ago_window(query, NOW) == ("", "")


def test_change_moment_with_recovery_still_gives_the_window():
    assert reltime.ago_window("2 小时前上线后慢了一阵,后来恢复了", NOW) == ("2026-03-01 08:20:00", "2026-03-01 08:40:00")


@pytest.mark.parametrize("query", [
    "1 小时前和 10 分钟前各报过一次",                       # 两处、又不是时段:不猜
    "3 小时前到 2 小时前、1 小时前到 30 分钟前各慢过一次",    # 两段:不猜
])
def test_ambiguous_relative_phrases_still_give_no_window(query):
    assert reltime.ago_window(query, NOW) == ("", "")
