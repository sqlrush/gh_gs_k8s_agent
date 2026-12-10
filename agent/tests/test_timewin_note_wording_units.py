"""按时段取快照的说明措辞(common/timewin.cover 给了 slack 时;1.6.1 r2 复核提出)。

  1. 起点和终点同一写法:写快照实际打的时刻和比所问早 / 晚多少,不写「不晚于 HH:MM 的最近一个快照」——
     按分钟读像是快照在那一分钟之前,其实可能就在这一分钟内(快照通常在整点后几秒才打);
  2. 只有一端动用了容忍时写「在 N 的容忍范围内」,两端都动用时才写「都在」;
  3. slack 为 0(「最近 N 分钟」、health 的时段)时说明一字不变。
时间轴与快照号都是虚构的。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common import timewin as T  # noqa: E402

NOW = dt.datetime(2030, 6, 1, 23, 0, 0)
TWO_MIN = dt.timedelta(minutes=2)


def t(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def snaps(*stamps):
    return [T.Point("snapshot", t(s), 500 + i) for i, s in enumerate(stamps)]


HOURLY = snaps("2030-06-01 12:41:21", "2030-06-01 13:41:21", "2030-06-01 14:41:21", "2030-06-01 15:41:21")


def test_only_the_end_uses_the_tolerance_and_the_start_shows_its_real_stamp():
    cov = T.cover(t("2030-06-01 13:41:27"), t("2030-06-01 14:41:27"), HOURLY, NOW, slack=TWO_MIN)
    assert (cov.start.ref, cov.end.ref) == (501, 502)
    assert "起点用的是 13:41:21 打的快照（比你要的 13:41:27 早 6 秒）" in cov.note
    assert "终点用的是 14:41:21 打的快照（终点比你要的 14:41:27 早 6 秒，在 2 分钟的容忍范围内" in cov.note
    assert "都在" not in cov.note and "不晚于" not in cov.note


def test_both_ends_inside_the_tolerance_say_both():
    cov = T.cover(t("2030-06-01 13:41:00"), t("2030-06-01 14:42:00"), HOURLY, NOW, slack=TWO_MIN)
    assert (cov.start.ref, cov.end.ref) == (501, 502)
    assert "起点比你要的 13:41:00 晚 21 秒、终点比你要的 14:42:00 早 39 秒，都在 2 分钟的容忍范围内" in cov.note


def test_a_short_window_inside_one_hour_names_both_stamps_and_how_far_out_they_are():
    cov = T.cover(t("2030-06-01 13:51:21"), t("2030-06-01 14:01:21"), HOURLY, NOW, slack=dt.timedelta(seconds=30))
    assert (cov.start.ref, cov.end.ref) == (501, 502)
    assert "起点用的是 13:41:21 打的快照（比你要的 13:51:21 早 10 分钟）" in cov.note
    assert "终点用的是 14:41:21 打的快照（比你要的 14:01:21 晚 40 分钟）" in cov.note
    assert "把你要的时间段完整包含在内" in cov.note and "容忍范围" not in cov.note


def test_minutes_apart_are_said_in_whole_minutes_with_about_when_not_exact():
    cov = T.cover(t("2030-06-01 13:51:48"), t("2030-06-01 14:01:48"), HOURLY, NOW, slack=dt.timedelta(seconds=30))
    assert "起点用的是 13:41:21 打的快照（比你要的 13:51:48 早约 10 分钟）" in cov.note
    assert "终点用的是 14:41:21 打的快照（比你要的 14:01:48 晚约 40 分钟）" in cov.note
    assert "分钟）" in cov.note and ".4 分钟" not in cov.note and ".6 分钟" not in cov.note


def test_a_snapshot_right_on_the_asked_moment_says_so():
    cov = T.cover(t("2030-06-01 13:41:21"), t("2030-06-01 14:41:21"), HOURLY, NOW, slack=TWO_MIN)
    assert "起点用的是 13:41:21 打的快照（正是你要的 13:41:21）" in cov.note
    assert "终点用的是 14:41:21 打的快照（正是你要的 14:41:21）" in cov.note


def test_without_slack_the_note_is_word_for_word_the_old_one():
    cov = T.cover(t("2030-06-01 13:50:00"), t("2030-06-01 14:00:00"), HOURLY, NOW)
    assert cov.note == ("你要看的是 06-01 13:50–14:00（10 分钟）。实际评估的是 快照 501（06-01 13:41） → 快照 502（06-01 14:41）"
                        "（60 分钟）：起点用的是不晚于 13:50 的最近一个快照，终点用的是不早于 14:00 的最近一个快照，"
                        "把你要的时间段完整包含在内，比你要的宽 50 分钟。结果是这 60 分钟的总增量，你要的那段里的冲高会被"
                        "摊薄一部分——累计计数器只能在已有的时刻之间相减。")
