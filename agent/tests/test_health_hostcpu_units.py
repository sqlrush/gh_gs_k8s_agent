"""时段体检给主机 CPU 使用率、IOWAIT、LOAD(操作系统口径,hostcpu.py,v1.6.1 r2)。假 runner,不连库。

**要钉死的事:** 原来时段体检只有 CPU time 与「CPU 占 DB time」,用户问「CPU 一直 90% 以上」时没有操作系统口径的
出处,读报告的人只能自己折算,或把「CPU 占 DB time」误读成 CPU 使用率。env.os_runtime 的时间是开机以来的累计值,
必须两次相减;终点在过去时不拿现在的值冒充当时的。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "hostcpu"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import hostcpu  # noqa: E402
import model  # noqa: E402
from common import access  # noqa: E402
from common.skillrecord import health as rec_health  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()


def _rows(busy, idle, iowait, load="61.20", cpus=64):
    vals = {"NUM_CPUS": cpus, "BUSY_TIME": busy, "IDLE_TIME": idle, "IOWAIT_TIME": iowait, "LOAD": load,
            "USER_TIME": busy * 0.8, "PHYSICAL_MEMORY_BYTES": 1 << 40}
    return [{"name": k, "value": str(v)} for k, v in sorted(vals.items())]


class _Seq:
    """依次返回给定的几次取数结果(或异常)。"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def run(self, name, params=None):
        assert name == hostcpu.SCRIPT
        got = self.answers[self.calls]
        self.calls += 1
        if isinstance(got, Exception):
            raise got
        return got


class _Clock:
    def __init__(self, *ticks):
        self.ticks = list(ticks)

    def __call__(self):
        return self.ticks.pop(0)


def _finish(runner, first_at=100.0, second_at=112.0, slept=None):
    first = hostcpu.take(runner, clock=_Clock(first_at))
    return hostcpu.finish(runner, first, TH, sleep=(slept.append if slept is not None else lambda s: None),
                          clock=_Clock(second_at, second_at))


def test_usage_is_the_busy_share_between_two_samples():
    # 12 秒里 64 个 CPU 共 76800 个百分之一秒:忙 71424(93%)、IOWAIT 768(1%)、空闲 4608
    r = _Seq(_rows(1_000_000, 5_000_000, 20_000), _rows(1_071_424, 5_004_608, 20_768))
    d = _finish(r)
    assert d.available and d.dimension == model.DIM_HOST
    assert d.headline == "主机 CPU 使用率 93.0%（操作系统口径）、IOWAIT 1.0%、LOAD 61.20（64 个 CPU，每个 CPU 0.96）"
    cell = dict((row[0], row[1]) for row in d.rows)
    assert cell["主机 CPU 使用率"].startswith("93.0%（操作系统口径，取数期间约 12 秒的平均")
    assert "不是 CPU 使用率" in cell["说明"], "点破「CPU 占 DB time」不是使用率"
    f = d.findings[0]
    assert f.code == "HOST_CPU_HIGH" and f.severity == model.Severity.WARN and f.value == "93.0%"


def test_moderate_usage_is_a_notice_and_low_usage_no_finding():
    notice = _finish(_Seq(_rows(0, 0, 0), _rows(85, 15, 0)))
    assert [f.severity for f in notice.findings] == [model.Severity.NOTICE]
    quiet = _finish(_Seq(_rows(0, 0, 0), _rows(30, 70, 0)))
    assert quiet.findings == [] and quiet.headline.startswith("主机 CPU 使用率 30.0%")


def test_a_short_gap_is_topped_up_before_the_second_sample():
    slept = []
    _finish(_Seq(_rows(0, 0, 0), _rows(50, 50, 0)), first_at=100.0, second_at=101.0, slept=slept)
    assert slept == [pytest.approx(hostcpu.MIN_GAP_S - 1.0)]
    slept = []
    _finish(_Seq(_rows(0, 0, 0), _rows(50, 50, 0)), first_at=100.0, second_at=110.0, slept=slept)
    assert slept == [], "体检本身已经隔够了,不干等"


def test_unavailable_script_degrades_with_the_reason_and_skips_the_second_sample():
    r = _Seq(access.QueryError("脚本 env.os_runtime 未登记"))
    d = _finish(r)
    assert d.available is False and "未登记" in d.note and r.calls == 1


def test_counters_going_backwards_are_not_a_usage():
    d = _finish(_Seq(_rows(500, 500, 0), _rows(100, 100, 0)))
    assert d.available is False and "算不出来" in d.note


def test_missing_load_says_so():
    rows = [r for r in _rows(50, 50, 0) if r["name"] != "LOAD"]
    d = _finish(_Seq(_rows(0, 0, 0), rows))
    assert "LOAD 取不到" in d.headline


def test_the_record_converter_knows_the_dimension():
    assert rec_health.SPECS[model.DIM_HOST].kv is True
