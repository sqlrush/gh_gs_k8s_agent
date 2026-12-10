"""首诊按时段取快照对时的端点容忍(winsnap.resolve / winprobe._pairs 共用 timewin.endpoint_slack)。

原先首诊调 timewin.cover 不给 slack:问一小时、终点只比整点快照晚几秒,就往后多取一个快照,评估成两小时,
数字被正常的那一小时稀释一倍。现在与 Top SQL 时段榜同一套端点容忍:min(2 分钟, 所问时长的 5%),
少掉的几秒照实写进说明;超出容忍仍往外取,保证包住。快照号、时刻都是虚构的。
"""
import datetime as dt

from common import timewin
from common.triage import winprobe, winsnap

SNAPS = {701: "2030-04-01 09:00:05", 702: "2030-04-01 10:00:05", 703: "2030-04-01 11:00:05",
         704: "2030-04-01 12:00:05"}
NOW = "2030-04-01 12:30:00"


class Runner:
    def __init__(self, snaps=SNAPS, now=NOW):
        self.snaps, self.now = snaps, now

    def run(self, name, values=None):
        if name == "health.live_counters":
            return [{"item": "now", "value": self.now}, {"item": "postmaster_start", "value": "2030-03-20 08:00:00"},
                    {"item": "stats_reset", "value": ""}]
        if name == "wdr.snapshots":
            return [{"snapshot_id": str(k), "start_ts": v, "end_ts": v} for k, v in sorted(self.snaps.items(), reverse=True)]
        return []


def _t(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def _pair(begin, end):
    plan = winsnap.resolve(Runner(), begin, end)
    return plan.begin_snap, plan.end_snap


def test_an_end_a_few_seconds_after_the_snapshot_keeps_one_hour():
    plan = winsnap.resolve(Runner(), "2030-04-01 10:00:10", "2030-04-01 11:00:10")   # 终点比快照 703 晚 5 秒
    assert (plan.begin_snap, plan.end_snap) == (702, 703) and plan.span_s == 3600
    assert (plan.base_begin_snap, plan.base_end_snap) == (701, 702)
    assert "终点比你要的 11:00:10 早 5 秒" in plan.note and "容忍范围内" in plan.note
    assert timewin.SNAP_SLACK_WHY in plan.note


def test_an_end_beyond_the_tolerance_still_takes_the_next_snapshot():
    assert _pair("2030-04-01 10:00:10", "2030-04-01 11:03:00") == (702, 704)       # 晚 175 秒 > 2 分钟


def test_a_start_a_few_seconds_before_the_snapshot_keeps_one_hour():
    assert _pair("2030-04-01 10:00:00", "2030-04-01 11:00:05") == (702, 703)       # 起点比快照 702 早 5 秒


def test_a_start_beyond_the_tolerance_still_takes_the_earlier_snapshot():
    assert _pair("2030-04-01 09:57:00", "2030-04-01 11:00:05") == (701, 703)       # 早 185 秒 > 2 分钟


def test_the_tolerance_shrinks_with_a_short_window():
    # 十分钟只容忍 30 秒:终点晚 40 秒就往后取
    assert _pair("2030-04-01 10:50:45", "2030-04-01 11:00:45") == (702, 704)
    assert _pair("2030-04-01 10:50:25", "2030-04-01 11:00:25") == (702, 703)


def test_winprobe_picks_the_same_pair_as_winsnap():
    prev, start, end = winprobe._pairs(_t("2030-04-01 10:00:10"), _t("2030-04-01 11:00:10"), Runner())
    assert (prev.ref, start.ref, end.ref) == (701, 702, 703)


def test_the_rule_is_the_one_topsql_uses():
    hour = timewin.endpoint_slack(_t("2030-04-01 10:00:00"), _t("2030-04-01 11:00:00"))
    assert hour == dt.timedelta(seconds=timewin.SNAP_SLACK_MAX_S)
    assert timewin.endpoint_slack(_t("2030-04-01 10:00:00"), _t("2030-04-01 10:10:00")) == dt.timedelta(seconds=30)
    assert timewin.endpoint_slack(_t("2030-04-01 10:00:00"), _t("2030-04-01 11:00:00"), explicit=False) == dt.timedelta(0)
