"""时间段端点的容忍(common/timewin.cover 的 slack;topsql --from/--to 传非零值)。

机制:WDR 快照通常在整点后几秒才打。用户按两个整点问一小时,严格「包住」要往前多退一个快照,
实际评估成两小时,排名和数字都被前一小时摊进来。给了 slack 时,起点取不晚于「用户起点 + slack」、
终点取不早于「用户终点 − slack」的时刻,少掉的几秒在说明里如实写出。slack 默认 0,原规则与原说明一字不变。
时间轴与快照号都是虚构的。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-topsql" / "scripts"
for _m in ("delta", "span", "render", "topsql"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

from common import timewin as T  # noqa: E402
import span as SP  # noqa: E402


def t(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def snap(i, s):
    return T.Point("snapshot", t(s), i)


# 每小时一个快照,都落在整点后 3 秒
HOURLY = [snap(101, "2030-01-05 08:00:03"), snap(102, "2030-01-05 09:00:03"),
          snap(103, "2030-01-05 10:00:03"), snap(104, "2030-01-05 11:00:03")]
NOW = t("2030-01-05 11:20:00")
TWO_MIN = dt.timedelta(minutes=2)


def test_without_slack_a_whole_hour_on_the_hour_widens_to_two_hours():
    cov = T.cover(t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"), HOURLY, NOW)
    assert (cov.start.ref, cov.end.ref) == (101, 103)
    assert "比你要的宽" in cov.note


def test_with_slack_the_hour_on_the_hour_uses_the_snapshots_a_few_seconds_after():
    cov = T.cover(t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"), HOURLY, NOW, slack=TWO_MIN)
    assert (cov.start.ref, cov.end.ref) == (102, 103)
    assert cov.complete
    assert "起点比你要的 09:00:00 晚 3 秒" in cov.note
    assert "2 分钟的容忍范围内" in cov.note
    assert "比你要的宽" not in cov.note


def test_with_slack_an_end_snapshot_a_few_seconds_early_counts_as_the_end():
    pts = [snap(201, "2030-01-05 08:59:58"), snap(202, "2030-01-05 09:59:57"), snap(203, "2030-01-05 10:59:58")]
    cov = T.cover(t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"), pts, NOW, slack=TWO_MIN)
    assert (cov.start.ref, cov.end.ref) == (201, 202)
    assert "终点比你要的 10:00:00 早 3 秒" in cov.note
    assert "终点用的是 09:59:57 打的快照" in cov.note


def test_slack_does_not_reach_a_snapshot_beyond_the_tolerance():
    pts = [snap(301, "2030-01-05 08:00:03"), snap(302, "2030-01-05 09:05:00"), snap(303, "2030-01-05 10:00:03")]
    cov = T.cover(t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"), pts, NOW, slack=TWO_MIN)
    assert cov.start.ref == 301
    assert "起点用的是 08:00:03 打的快照（比你要的 09:00:00 早 60 分钟）" in cov.note   # 给了 slack:写实际时刻与差多少


def test_slack_never_turns_an_end_at_now_into_an_earlier_snapshot():
    pts = HOURLY + [snap(105, "2030-01-05 11:19:30")]
    cov = T.cover(t("2030-01-05 10:00:00"), NOW, pts, NOW, slack=TWO_MIN)
    assert cov.end.kind == "live"
    assert "终点是此刻" in cov.note


def test_zero_slack_keeps_the_original_note_word_for_word():
    a = T.cover(t("2030-01-05 09:10:00"), t("2030-01-05 10:10:00"), HOURLY, NOW)
    b = T.cover(t("2030-01-05 09:10:00"), t("2030-01-05 10:10:00"), HOURLY, NOW, slack=dt.timedelta(0))
    assert a == b
    assert "容忍" not in a.note


def test_topsql_tolerance_is_two_minutes_or_five_percent_of_the_span_whichever_is_smaller():
    hour = SP.endpoint_slack(t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"), explicit=True)
    ten = SP.endpoint_slack(t("2030-01-05 09:00:00"), t("2030-01-05 09:10:00"), explicit=True)
    assert hour == dt.timedelta(seconds=SP.SNAP_SLACK_MAX_S)
    assert ten == dt.timedelta(seconds=600 * SP.SNAP_SLACK_SHARE)


def test_topsql_window_mode_gets_no_tolerance():
    assert SP.endpoint_slack(t("2030-01-05 09:00:00"), NOW, explicit=False) == dt.timedelta(0)


# ---------------------------------------------------------------- 口径行末尾的重跑写法(span.rerun_hint)

LATE = [snap(401, "2030-01-05 08:05:00"), snap(402, "2030-01-05 09:05:00"), snap(403, "2030-01-05 10:05:00")]


def test_still_twice_as_wide_after_the_tolerance_gives_a_copyable_from():
    want = (t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"))
    cov = T.cover(*want, LATE, NOW, slack=SP.endpoint_slack(*want, explicit=True))
    assert (cov.start.ref, cov.end.ref) == (401, 403)
    assert not SP.widened(cov)                       # 正好两倍,表格上方的醒目提示不出
    hint = SP.rerun_hint(cov, LATE, window_mode=False)
    assert "`--from '2030-01-05 09:05:00' --to '2030-01-05 10:05:00'`" in hint and "--to 不变" not in hint
    assert "不计入" in hint


def test_no_rerun_hint_when_the_tolerance_already_fits_the_window():
    want = (t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"))
    cov = T.cover(*want, HOURLY, NOW, slack=SP.endpoint_slack(*want, explicit=True))
    assert SP.rerun_hint(cov, HOURLY, window_mode=False) == ""


def test_no_rerun_hint_in_window_mode_or_when_the_warning_above_the_table_already_has_it():
    want = (t("2030-01-05 09:00:00"), t("2030-01-05 10:00:00"))
    cov = T.cover(*want, LATE, NOW)
    assert SP.rerun_hint(cov, LATE, window_mode=True) == ""
    short = T.cover(t("2030-01-05 08:30:00"), t("2030-01-05 09:10:00"), LATE, NOW)
    assert SP.widened(short) and SP._later_points(short, LATE)      # 有更近的起点,但醒目提示里已经给了
    assert SP.rerun_hint(short, LATE, window_mode=False) == ""
