"""首诊窗口模式自取数(common/triage/winprobe.py,1.6.1)。

机制:所问时段过去之后,首诊原来只看累计榜和覆盖说明,判「缺证」就收口;台账里没有任何那段时间的实测,
潜在根因无从引用。这里核对:gs_asp 分钟级活跃会话对之前同长一段(峰值分钟、头号应用、倍数、是否激增);
timewin.cover 选包住时段的快照对,与之前同样长的一对比较回滚增量(快照间隔明说);内存类问题读动态内存峰值
(明说没有时间);取不到就不入账。应用名、快照号都是虚构的,全部不连库。
"""
import datetime as dt
import pathlib
import sys

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.grmp.errors import QueryError  # noqa: E402
from common.triage import winprobe  # noqa: E402

B, E = dt.datetime(2026, 3, 1, 9, 0), dt.datetime(2026, 3, 1, 9, 10)


class _Runner:
    def __init__(self, data, fail=()):
        self.data, self.fail, self.calls = data, set(fail), []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script in self.fail:
            raise QueryError("模拟失败")
        rows = self.data.get(script, [])
        return rows(values) if callable(rows) else rows


def _asp(cur, base):
    def rows(values):
        src = cur if values["begin_time"] >= B.strftime("%Y-%m-%d %H:%M:%S") else base
        return [{"minute_ts": m + ":00", "app_name": app, "avg_active": v}
                for m, apps in src.items() for app, v in apps.items()]
    return rows


_FLAT = {"2026-03-01 08:%02d" % m: {"app-a": 10.0, "app-b": 8.0} for m in range(50, 60)}
_STORM = {**{"2026-03-01 09:%02d" % m: {"app-a": 10.0, "app-b": 8.0} for m in range(0, 10)},
          "2026-03-01 09:04": {"app-a": 300.0, "app-b": 9.0}}


def test_active_surge_names_the_peak_minute_and_top_app():
    r = _Runner({winprobe.ASP_SCRIPT: _asp(_STORM, _FLAT)})
    fact, = winprobe.active(r, B, E)
    assert fact.metric == winprobe.METRIC_ACTIVE_SURGE and fact.objects == ("app-a",)
    assert fact.value == 309.0 and fact.baseline == 18.0
    assert "09:04" in fact.summary and "app-a 300.0" in fact.summary and "17.2 倍" in fact.summary
    assert "分钟级" in fact.summary and "空闲连接不采样" in fact.summary
    (_, cur), (_, base) = r.calls
    assert (cur["begin_time"], cur["end_time"]) == ("2026-03-01 09:00:00", "2026-03-01 09:10:00")
    assert (base["begin_time"], base["end_time"]) == ("2026-03-01 08:50:00", "2026-03-01 09:00:00")


def test_active_without_surge_is_recorded_as_a_plain_peak():
    r = _Runner({winprobe.ASP_SCRIPT: _asp({k.replace("08:5", "09:0"): v for k, v in _FLAT.items()}, _FLAT)})
    fact, = winprobe.active(r, B, E)
    assert fact.metric == winprobe.METRIC_ACTIVE_PEAK and "倍" in fact.summary


def test_active_without_samples_or_on_failure_records_nothing():
    assert winprobe.active(_Runner({winprobe.ASP_SCRIPT: []}), B, E) == ()
    assert winprobe.active(_Runner({}, fail={winprobe.ASP_SCRIPT}), B, E) == ()


def _snaps(*pairs):
    return [{"snapshot_id": sid, "start_ts": ts} for sid, ts in pairs]


_CLOCK = [{"item": "now", "value": "2026-03-01 10:30:00"}, {"item": "postmaster_start", "value": "2026-02-20 00:00:00"}]
_POINTS = _snaps((101, "2026-03-01 07:01:00"), (102, "2026-03-01 08:01:00"), (103, "2026-03-01 09:01:00"),
                 (104, "2026-03-01 10:01:00"))


def _load(rollbacks, commits=(0, 100, 250, 400)):
    return [{"snapshot_id": sid, "xact_rollback": rb, "xact_commit": c}
            for sid, rb, c in zip((101, 102, 103, 104), rollbacks, commits)]


def test_wdr_compares_the_covering_pair_with_the_pair_before():
    asked_b, asked_e = dt.datetime(2026, 3, 1, 9, 10), dt.datetime(2026, 3, 1, 9, 20)
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS,
                 winprobe.LOAD_SCRIPT: _load((10, 50, 220, 2620))})
    fact, = winprobe.wdr(r, asked_b, asked_e)
    assert fact.metric == winprobe.METRIC_ROLLBACK_SURGE and (fact.value, fact.baseline) == (2400, 170)
    assert "快照 103" in fact.summary and "快照 104" in fact.summary and "快照 102" in fact.summary
    assert "快照 快照" not in fact.summary
    assert "约 60 分钟" in fact.summary and "看不出" in fact.summary and "14.1 倍" in fact.summary
    assert (winprobe.LOAD_SCRIPT, {"begin_snap": 102, "end_snap": 104}) in r.calls


def test_wdr_small_rollback_is_not_a_surge():
    asked_b, asked_e = dt.datetime(2026, 3, 1, 9, 10), dt.datetime(2026, 3, 1, 9, 20)
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS, winprobe.LOAD_SCRIPT: _load((1, 2, 3, 40))})
    fact, = winprobe.wdr(r, asked_b, asked_e)
    assert fact.metric == winprobe.METRIC_ROLLBACK


def test_wdr_records_nothing_when_no_snapshot_pair_covers_the_window():
    late_b, late_e = dt.datetime(2026, 3, 1, 10, 10), dt.datetime(2026, 3, 1, 10, 20)   # 之后还没有快照
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS, winprobe.LOAD_SCRIPT: _load((1, 2, 3, 4))})
    assert winprobe.wdr(r, late_b, late_e) == ()
    assert winprobe.wdr(_Runner({"wdr.snapshots": _POINTS}), B, E) == ()                 # 取不到数据库时钟
    assert winprobe.wdr(_Runner({"health.live_counters": _CLOCK}), B, E) == ()          # 没有快照


def test_wdr_counter_reset_inside_the_pair_records_nothing():
    asked_b, asked_e = dt.datetime(2026, 3, 1, 9, 10), dt.datetime(2026, 3, 1, 9, 20)
    r = _Runner({"health.live_counters": _CLOCK, "wdr.snapshots": _POINTS, winprobe.LOAD_SCRIPT: _load((1, 2, 300, 4))})
    assert winprobe.wdr(r, asked_b, asked_e) == ()


def test_peak_memory_says_it_has_no_time():
    rows = [{"memorytype": "max_dynamic_memory", "memorymbytes": "32000"},
            {"memorytype": "dynamic_peak_memory", "memorymbytes": "31990"}]
    fact, = winprobe.peak_memory(_Runner({winprobe.MEM_SCRIPT: rows}))
    assert fact.metric == winprobe.METRIC_PEAK_NEAR and fact.value == 100.0 and fact.category == "memory"
    assert "没有时间" in fact.summary and "实例启动以来" in fact.summary
    low = [{"memorytype": "max_dynamic_memory", "memorymbytes": "32000"},
           {"memorytype": "dynamic_peak_memory", "memorymbytes": "8000"}]
    assert winprobe.peak_memory(_Runner({winprobe.MEM_SCRIPT: low}))[0].metric == winprobe.METRIC_PEAK
    assert winprobe.peak_memory(_Runner({}, fail={winprobe.MEM_SCRIPT})) == ()


def test_tasks_only_for_a_valid_window_and_memory_only_when_asked():
    r = _Runner({})
    assert set(winprobe.tasks(r, "2026-03-01 09:00", "2026-03-01 09:10", memory=False)) == {
        winprobe.TASK_ACTIVE, winprobe.TASK_WDR}
    assert winprobe.TASK_MEMORY in winprobe.tasks(r, "2026-03-01 09:00:00", "2026-03-01 09:10:00", memory=True)
    assert winprobe.tasks(r, "2026-03-01 09:10", "2026-03-01 09:00", memory=True) == {}
    assert winprobe.tasks(r, "", "", memory=True) == {}
    assert r.calls == []


def test_facts_of_keeps_a_fixed_order_and_ignores_failed_tasks():
    a = winprobe.Fact(winprobe.TASK_ACTIVE, "a", winprobe.METRIC_ACTIVE_PEAK)
    w = winprobe.Fact(winprobe.TASK_WDR, "w", winprobe.METRIC_ROLLBACK)
    raw = {winprobe.TASK_WDR: (w,), winprobe.TASK_ACTIVE: (a,), winprobe.TASK_MEMORY: TimeoutError("x")}
    assert winprobe.facts_of(raw) == (a, w)


def test_memory_question_is_generic():
    assert winprobe.memory_question("报了 memory is temporarily unavailable")
    assert winprobe.memory_question("内存冲高") and winprobe.memory_question("OOM 了")
    assert not winprobe.memory_question("查询变慢")
