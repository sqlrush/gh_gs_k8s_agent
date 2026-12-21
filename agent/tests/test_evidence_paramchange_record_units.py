"""参数变更记录(common/evidence/paramchange.py、common/skillrecord/changes.py、gaussdb-changes,v1.7.0)。

钉住:取值换算(64MB = 65536 kB = 67108864 字节,30s = 30000 ms,开关按文本);库内快照差异与平台参数修改历史都认成变更记录,
平台修改失败的行不算;gaussdb-changes 给了 --begin-snap/--end-snap 时 JSON 带两次快照的编号与时刻,记录的口径写成
「WDR 快照 A → B（起 – 止）之间」、ts 取后一次快照;老输出照旧写「输出里没有快照号与时刻」。样例是通用假名字。
"""
import datetime as dt
import importlib.util
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import param_change_fixture as fx  # noqa: E402
from common.skillrecord import changes  # noqa: E402


def test_values_are_compared_after_unit_conversion():
    from common.evidence import paramchange
    assert paramchange.value_of("64MB") == paramchange.value_of("65536", "kB") == ("空间", 67108864)
    assert paramchange.value_of("30s") == paramchange.value_of("30000", "ms")
    assert paramchange.value_of("on") == ("文本", "on") and paramchange.value_of("<absent>") is None
    assert paramchange.value_of("1000") == ("数", 1000)


def test_snapshot_and_platform_records_are_change_records():
    from common.evidence import paramchange
    timed = paramchange.changes_of(fx.guc_record())[0]
    assert (timed.param, timed.old, timed.new, timed.unit) == ("work_mem", "65536", "4096", "kB")
    assert timed.begin == dt.datetime(2030, 1, 2, 10, 0) and timed.end == dt.datetime(2030, 1, 2, 11, 0)
    assert "work_mem 65536 kB → 4096 kB" in timed.describe()
    untimed = paramchange.changes_of(fx.guc_record(scope=fx.UNTIMED_SCOPE))[0]
    assert not untimed.timed and untimed.complete
    platform = paramchange.changes_of(fx.platform_history())[0]
    assert platform.begin == platform.end == dt.datetime(2030, 1, 2, 10, 20) and platform.kind == paramchange.PLATFORM_KIND
    assert not paramchange.changes_of(fx.override_record()) and not paramchange.changes_of(fx.avg_ms())


def test_failed_platform_modification_is_not_a_change():
    from common.evidence import paramchange
    item = fx.platform_history()
    item.value["rows"][0]["update_result"] = "FAILED"
    assert paramchange.changes_of(item) == ()


def test_record_scope_carries_the_two_snapshots_when_the_output_has_them():
    row = {"param_name": "work_mem", "old_val": "65536", "new_val": "4096", "unit": "kB", "context": "user"}
    payload = {"hours": 24, "config_diff_count": 1, "config_diffs": [row],
               "config_diff_snapshots": {"begin_snap": 101, "end_snap": 102, "begin_at": "2030-01-02 10:00:00",
                                         "end_at": "2030-01-02 11:00:00"}}
    item = [i for i in changes.convert(payload) if i["category"] == changes.CAT_GUC][0]
    assert item["scope"] == fx.TIMED_SCOPE and item["ts"] == "2030-01-02 11:00:00"
    no_time = dict(payload, config_diff_snapshots={"begin_snap": 101, "end_snap": 102, "begin_at": "", "end_at": ""})
    item = [i for i in changes.convert(no_time) if i["category"] == changes.CAT_GUC][0]
    assert "WDR 快照 101 → 102 之间（输出里没有这两次快照的时刻）" == item["scope"] and item["ts"] == ""
    old = {k: v for k, v in payload.items() if k != "config_diff_snapshots"}
    item = [i for i in changes.convert(old) if i["category"] == changes.CAT_GUC][0]
    assert item["scope"] == fx.UNTIMED_SCOPE


class _Runner:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def run(self, name, params):
        self.calls.append((name, params))
        return self.rows


def test_changes_skill_reports_the_snapshot_times_it_compared():
    script = _ROOT / "skills" / "gaussdb-changes" / "scripts" / "changes.py"
    spec = importlib.util.spec_from_file_location("changes_snapshot_cli", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    runner = _Runner([{"snapshot_id": 102, "start_ts": "2030-01-02 11:00:00", "end_ts": "2030-01-02 11:00:05"},
                      {"snapshot_id": 101, "start_ts": "2030-01-02 10:00:00", "end_ts": "2030-01-02 10:00:05"}])
    points = mod.windata.snapshot_points(runner)
    snaps = mod._diff_snapshots(points, 101, 102)
    assert snaps == {"begin_snap": 101, "end_snap": 102, "begin_at": "2030-01-02 10:00:00", "end_at": "2030-01-02 11:00:00"}
    assert "WDR 快照 101 → 102" in mod._snapshot_line(snaps) and mod.AUTO_NOTE not in mod._snapshot_line(snaps)
    assert mod._diff_snapshots(points, None, 102) == {} and mod._diff_snapshots(points, 102, 101) == {}


def _changes_module():
    script = _ROOT / "skills" / "gaussdb-changes" / "scripts" / "changes.py"
    spec = importlib.util.spec_from_file_location("changes_auto_cli", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _hourly(first_id, first_ts, n):
    import datetime as dt
    start = dt.datetime.strptime(first_ts, "%Y-%m-%d %H:%M:%S")
    return [{"snapshot_id": first_id + i, "start_ts": (start + dt.timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")}
            for i in range(n)]


def test_changes_skill_picks_snapshots_when_none_given():
    """v1.7.3 rc5:没给快照区间时参数差异原先根本不比,「前一晚改了参数」只看现值看不出来。
    按回溯小时数自动取最近一次与窗口起点前最近的一次;保留不够长时取最早的一次;给了就用给的。"""
    from argparse import Namespace
    mod = _changes_module()
    points = mod.windata.snapshot_points(_Runner(_hourly(200, "2030-01-01 08:00:00", 30)))   # 01-01 08:00 起每小时一次
    begin, end, auto = mod._diff_range(Namespace(begin_snap=None, end_snap=None, hours=24), points)
    assert (begin, end, auto) == (205, 229, True)                    # 01-02 13:00 往前 24 小时 → 01-01 13:00
    line = mod._snapshot_line(mod._diff_snapshots(points, begin, end, auto))
    assert "WDR 快照 205 → 229（2030-01-01 13:00:00 → 2030-01-02 13:00:00）" + mod.AUTO_NOTE in line
    assert mod._diff_range(Namespace(begin_snap=None, end_snap=None, hours=72), points)[:2] == (200, 229)
    assert mod._diff_range(Namespace(begin_snap=210, end_snap=212, hours=24), points) == (210, 212, False)
    one = mod.windata.snapshot_points(_Runner(_hourly(1, "2030-01-01 08:00:00", 1)))
    assert mod._diff_range(Namespace(begin_snap=None, end_snap=None, hours=24), one) == (None, None, False)
