"""Top SQL 时段榜:重跑写法两端都给、相对写法的端点容忍(span.tighter / rerun_hint / endpoint_slack)。

机制:
  ① 原先窗口宽出时只建议改起点、写「--to 不变」:终点被推到后一个快照时照着重跑仍多吞一段;
     「--to 不变」也容易被读成不写 --to(= 到此刻)。现在两端各自往里收,`--from … --to …` 都写明。
  ② `Nm-ago` / `Nh-ago` / `now` 的参照时刻是脚本运行那一刻,智能体常在提问几分钟后才调用,端点整体漂几分钟;
     相对写法的容忍放宽到 min(10 分钟, 所问时长的 10%),绝对时刻仍是 min(2 分钟, 5%)。口径行写明差了多少、为什么。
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


# 每小时一个快照,落在整点后 2 分 30 秒(超出绝对时刻 2 分钟的容忍)
PTS = [snap(501, "2030-03-02 05:02:30"), snap(502, "2030-03-02 06:02:30"), snap(503, "2030-03-02 07:02:30"),
       snap(504, "2030-03-02 08:02:30")]
NOW = t("2030-03-02 08:40:00")


def cover(a, b, pts=PTS, now=NOW, relative=False):
    want = (t(a), t(b))
    slack = SP.endpoint_slack(*want, explicit=True, relative=relative)
    return T.cover(*want, pts, now, slack=slack, slack_why=SP.slack_why(relative))


def test_a_widened_start_gets_both_ends_in_the_rerun_and_no_to_unchanged():
    cov = cover("2030-03-02 06:00:00", "2030-03-02 07:02:00")
    assert (cov.start.ref, cov.end.ref) == (501, 503)
    hint = SP.rerun_hint(cov, PTS, window_mode=False)
    assert "可以重跑：`--from '2030-03-02 06:02:30' --to '2030-03-02 07:02:30'`" in hint
    assert "--to 不变" not in hint
    assert "06:00:00 到 06:02:30（2.5 分钟）不计入" in hint


def test_an_end_pushed_to_the_next_snapshot_is_pulled_back_too():
    cov = cover("2030-03-02 05:03:00", "2030-03-02 07:10:00")         # 终点被推到 08:02:30,多吞 52.5 分钟
    assert (cov.start.ref, cov.end.ref) == (501, 504)
    start, end = SP.tighter(cov, PTS)
    assert (start.ref, end.ref) == (501, 503)
    hint = SP.rerun_hint(cov, PTS, window_mode=False)
    assert "`--from '2030-03-02 05:02:30' --to '2030-03-02 07:02:30'`" in hint
    assert "07:02:30 到 07:10:00（7.5 分钟）不计入" in hint


def test_an_end_is_not_pulled_back_when_that_would_lose_more_than_it_saves():
    cov = cover("2030-03-02 05:03:00", "2030-03-02 07:50:00")         # 终点 08:02:30 只多 12.5 分钟,收回去要少 47.5 分钟
    assert SP.tighter(cov, PTS) is None
    assert SP.rerun_hint(cov, PTS, window_mode=False) == ""


def test_the_warning_above_the_table_gives_both_ends_as_well():
    cov = cover("2030-03-02 06:30:00", "2030-03-02 07:05:00")         # 06:02:30 → 08:02:30,宽出三倍多
    assert SP.widened(cov) and (cov.start.ref, cov.end.ref) == (502, 504)
    warning = SP.window_warning(cov, PTS, 0, False, window_mode=False)
    assert "建议重跑：`--from '2030-03-02 06:02:30' --to '2030-03-02 07:02:30'`" in warning
    assert "--to 不变" not in warning
    narrow = cover("2030-03-02 06:10:00", "2030-03-02 06:30:00")      # 两个快照之间,没有更近的时刻
    assert "只能评估到这个精度" in SP.window_warning(narrow, PTS, 0, False, window_mode=False)


def test_no_rerun_when_the_only_inner_snapshot_would_cut_away_a_big_part_of_the_request():
    cov = cover("2030-03-02 06:40:00", "2030-03-02 07:25:00")         # 中间的 07:02:30 离两端都是 22.5 分钟
    assert SP.widened(cov) and SP.tighter(cov, PTS) is None
    warning = SP.window_warning(cov, PTS, 0, False, window_mode=False)
    assert "收到它会少掉你要的一大段" in warning and "建议重跑" not in warning
    assert "`--from '2030-03-02 07:02:30'" not in warning


def test_a_live_end_is_written_as_to_now():
    pts = PTS + [snap(505, "2030-03-02 08:30:00")]
    cov = cover("2030-03-02 08:00:00", "2030-03-02 08:40:00", pts=pts)
    assert cov.end.kind == "live"
    hint = SP.rerun_hint(cov, pts, window_mode=False) or SP.window_warning(cov, pts, 0, False, window_mode=False)
    assert "--to now`" in hint


def test_relative_endpoints_get_ten_percent_up_to_ten_minutes():
    a, b = t("2030-03-02 06:00:00"), t("2030-03-02 08:00:00")
    assert SP.endpoint_slack(a, b, explicit=True, relative=True) == dt.timedelta(seconds=SP.REL_SLACK_MAX_S)
    assert SP.endpoint_slack(a, b, explicit=True, relative=False) == dt.timedelta(seconds=SP.SNAP_SLACK_MAX_S)
    c = t("2030-03-02 06:30:00")
    assert SP.endpoint_slack(a, c, explicit=True, relative=True) == dt.timedelta(seconds=1800 * SP.REL_SLACK_SHARE)


def test_relative_tolerance_absorbs_a_few_minutes_of_drift_and_says_why():
    absolute = cover("2030-03-02 06:00:00", "2030-03-02 07:00:00")
    relative = cover("2030-03-02 06:00:00", "2030-03-02 07:00:00", relative=True)
    assert (absolute.start.ref, absolute.end.ref) == (501, 503)        # 2 分钟不够,往外多退一个快照
    assert (relative.start.ref, relative.end.ref) == (502, 503)
    assert "起点比你要的 06:00:00 晚 2.5 分钟" in relative.note
    assert "6 分钟的容忍范围内" in relative.note and SP.REL_SLACK_WHY in relative.note


def test_relative_spellings_are_recognised():
    assert SP.is_relative("30m-ago") and SP.is_relative(" 2H-ago ") and SP.is_relative("now")
    assert not SP.is_relative("2030-03-02 06:00") and not SP.is_relative("") and not SP.is_relative(None)


def test_now_is_accepted_as_an_endpoint():
    now = t("2030-03-02 08:40:00")
    assert T.parse_time("now", "结束时间", now) == now
    assert T.parse_span("30m-ago", "now", "", now) == (t("2030-03-02 08:10:00"), now)


# ③ 收紧后只剩所问时段的一小截(不到 MIN_COVER_SHARE)时不给重跑写法:
#    例如问「12 分钟前到现在」,中间唯一的时刻是两分钟前留的采样,收过去只剩两分钟。
def own_sample(s):
    return T.Point("sample", t(s), object())


def test_a_tightened_window_covering_under_half_of_the_request_is_not_suggested():
    pts = PTS + [own_sample("2030-03-02 08:38:00")]
    cov = cover("2030-03-02 08:28:00", "2030-03-02 08:40:00", pts=pts, relative=True)
    assert (cov.start.ref, cov.end.kind) == (504, "live") and SP.widened(cov)
    assert SP.tighter(cov, pts) is None
    warning = SP.window_warning(cov, pts, 0, False, window_mode=False)
    assert "`--from '2030-03-02 08:38:00'" not in warning and "建议重跑" not in warning
    assert "你要的时段里只有" in warning and "收到它会少掉你要的一大段" in warning
    assert "累计值只能在已有的时刻之间相减" in warning
    assert "gaussdb-health `--from '2030-03-02 08:28:00'`" in warning and "按分钟的活跃会话" in warning
    assert "--live-sample" in warning


def test_minute_sources_for_a_past_window_give_both_ends_and_no_live_sample():
    cov = cover("2030-03-02 06:40:00", "2030-03-02 07:25:00")
    text = SP.minute_sources(cov)
    assert "`--from '2030-03-02 06:40:00' --to '2030-03-02 07:25:00'`" in text and "--live-sample" not in text


def test_cover_share_measures_the_overlap_with_the_request():
    cov = cover("2030-03-02 06:00:00", "2030-03-02 07:02:00")
    start, end = SP.tighter(cov, PTS)
    assert SP.cover_share(cov, start, end) > SP.MIN_COVER_SHARE
    assert SP.cover_share(cov, snap(9, "2030-03-02 07:01:00"), snap(10, "2030-03-02 07:02:00")) < SP.MIN_COVER_SHARE


def test_no_point_inside_the_request_is_said_plainly():
    cov = cover("2030-03-02 06:10:00", "2030-03-02 06:30:00")
    text = SP._no_rerun_text(cov, [snap(9, "2030-03-02 06:45:00")])
    assert text.startswith("你要的时段里没有快照") and "gaussdb-health `--from '2030-03-02 06:10:00'" in text
