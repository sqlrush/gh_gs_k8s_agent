"""WDR Top SQL 榜首「高耗时但 CPU 极低」按数据 IO 分流(2026-12-08 v1.6.1,skills/gaussdb-wdr/scripts/wdr_lowcpu.py)。

回放 SQL-3 抓到的误判:受害语句 1736620984 单次 61.30 ms,其中 55.69 ms 在读盘,报告却写「阻塞/睡眠主导
(锁/等待/pg_sleep)」,下一步还发 lockwait —— 把读的人引到锁上。钉住:
  ① CPU 低、数据 IO 占大头 → WDR_TOPSQL_IO_BOUND,写 IO 主导与 IO 占比,下一步看物理读 / 执行计划,不发 lockwait;
  ② CPU、IO 都低 → 仍是 WDR_TOPSQL_LOW_CPU(阻塞/睡眠主导),下一步查锁;
  ③ 数据 IO 分项取不到(老白名单没有 diag.sql_baseline_compare、两端配不齐、计数为空)或 IO 不高不低
     → WDR_TOPSQL_LOW_CPU_UNCLEAR,措辞留余地,不断言是锁;
  ④ 阈值在 thresholds.py 里,改阈值分流跟着变;榜首 CPU 不低时不多发那一次查询。
"""
from __future__ import annotations

import dataclasses
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"
for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "followup", "wdr_lowcpu"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C                                   # noqa: E402
import followup                                          # noqa: E402
import thresholds                                        # noqa: E402
import wdr_lowcpu                                        # noqa: E402
from common import access                                # noqa: E402
from model import Options, Window                        # noqa: E402

IO_SCRIPT = "diag.sql_baseline_compare"
SQL3 = "1736620984"


class Runner:
    """wdr.top_sql 给预设的榜;数据 IO 那条给 io(列表)或抛 io(异常)。"""

    def __init__(self, rows, io=()):
        self.rows, self.io, self.calls = rows, io, []

    def run(self, name, params=None):
        self.calls.append((name, dict(params or {})))
        if name == IO_SCRIPT:
            if isinstance(self.io, Exception):
                raise self.io
            return list(self.io)
        assert name == "wdr.top_sql"
        return self.rows


def _row(sid, elapsed_s, cpu_s, calls=1, phys=0, query="SELECT * FROM trade.t_order WHERE cust_no = $1"):
    return {"window_status": "measured", "sid": sid, "query": query, "calls": str(calls),
            "elapsed_us": str(int(elapsed_s * 1e6)), "cpu_us": str(int(cpu_s * 1e6)),
            "spill_kb": "0", "phys_blocks": str(phys)}


def _io(sid, io_s):
    return {"sql_id": sid, "cur_db_ms": "1", "cur_cpu_ms": "1", "cur_io_ms": "%.2f" % (io_s * 1000)}


def _opt(th=None):
    o = Options(begin=9221, end=9222, top=10, thresholds=th or thresholds.default_thresholds())
    o.db_time_us = 173_000_000_000
    return o


# SQL-3 那一小时:18.2 万次 × 61.30 ms,CPU 4.01 ms、读盘 55.69 ms
SQL3_ROW = _row(SQL3, 11179.11, 731.28, calls=182364, phys=13682793)
SQL3_IO = _io(SQL3, 182364 * 0.05569)


def _low(d):
    return [f for f in d.findings if f.code.startswith(("WDR_TOPSQL_LOW_CPU", "WDR_TOPSQL_IO_BOUND"))]


def _plan(findings):
    w = Window(begin_id=9221, end_id=9222, begin_ts="2026-12-08 10:00:03", end_ts="2026-12-08 11:00:04")
    return [s.cmd for s in followup.plan(findings, w)]


def test_io_dominated_statement_is_called_io_bound_not_blocked():
    r = Runner([SQL3_ROW], io=[SQL3_IO])
    d = C.collect_topsql(r, _opt())
    [f] = _low(d)
    assert f.code == "WDR_TOPSQL_IO_BOUND" and f.sql_id == SQL3
    assert "数据 IO 占其耗时 90.8%" in f.value and "CPU 6.5%" in f.value
    assert "IO 主导" in f.evidence and "物理读（本窗 13682793 块）" in f.evidence and "缓存命中" in f.evidence
    assert "阻塞" not in f.evidence and "pg_sleep" not in f.evidence and "锁/等待" not in f.evidence
    cmds = _plan([f])
    assert any("sqltune.py " + SQL3 in c for c in cmds)
    assert not any("lockwait" in c for c in cmds), "读盘主导的不该引去查锁"


def test_io_lookup_uses_this_window_as_both_sides_and_only_when_cpu_is_low():
    r = Runner([SQL3_ROW], io=[SQL3_IO])
    C.collect_topsql(r, _opt())
    [(name, params)] = [c for c in r.calls if c[0] == IO_SCRIPT]
    assert params["cur_b"] == params["base_b"] == 9221 and params["cur_e"] == params["base_e"] == 9222
    busy = Runner([_row("plan1", 1142.0, 698.0)], io=[_io("plan1", 10.0)])
    C.collect_topsql(busy, _opt())
    assert IO_SCRIPT not in [c[0] for c in busy.calls], "榜首在真干活时不多发这一次查询"


def test_low_cpu_and_low_io_is_still_blocked_or_sleeping():
    r = Runner([_row("lock1", 5963.14, 0.03, calls=76, phys=33)], io=[_io("lock1", 0.12)])
    d = C.collect_topsql(r, _opt())
    [f] = _low(d)
    assert f.code == "WDR_TOPSQL_LOW_CPU"
    assert "阻塞/睡眠主导" in f.evidence and "数据 IO 0.0%" in f.value
    assert "既不在 CPU 也不在读盘" in f.evidence
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py" in _plan([f])


def _assert_unclear(f, sid):
    assert f.code == "WDR_TOPSQL_LOW_CPU_UNCLEAR" and f.sql_id == sid
    assert "阻塞/睡眠主导" not in f.evidence and "不能直接当成锁" in f.evidence
    cmds = _plan([f])
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py" not in cmds   # 不发「此刻查锁」
    assert any("sqltune.py " + sid in c for c in cmds)


def test_missing_io_split_does_not_assert_a_lock():
    """老白名单(v1.6.0 之前)没有 diag.sql_baseline_compare:取数失败,只说时间不在 CPU 上。"""
    r = Runner([SQL3_ROW], io=access.QueryError("脚本 diag.sql_baseline_compare 未登记"))
    d = C.collect_topsql(r, _opt())
    [f] = _low(d)
    _assert_unclear(f, SQL3)
    assert "数据 IO 分项取不到" in f.value and "未登记" in f.evidence
    assert "可能在读盘，也可能在锁等待或睡眠上" in f.evidence


def test_unpaired_or_null_io_counts_as_missing():
    for io in ([], [_io("other", 5.0)], [dict(SQL3_IO, cur_io_ms="")]):
        d = C.collect_topsql(Runner([SQL3_ROW], io=io), _opt())
        [f] = _low(d)
        _assert_unclear(f, SQL3)
        assert "数据 IO 分项取不到" in f.value


def test_middle_io_share_is_reported_without_picking_a_side():
    r = Runner([_row("mix1", 1000.0, 50.0)], io=[_io("mix1", 350.0)])
    d = C.collect_topsql(r, _opt())
    [f] = _low(d)
    _assert_unclear(f, "mix1")
    assert "数据 IO 35.0%" in f.value and "读盘约 35%、其余约 60%" in f.evidence


def test_split_follows_the_thresholds_in_config():
    th = thresholds.default_thresholds()
    assert (th.top_sql_low_cpu_ratio, th.top_sql_io_bound_ratio, th.top_sql_low_io_ratio) == (0.10, 0.5, 0.2)
    strict = dataclasses.replace(th, top_sql_io_bound_ratio=0.95)
    [f] = _low(C.collect_topsql(Runner([SQL3_ROW], io=[SQL3_IO]), _opt(strict)))
    assert f.code == "WDR_TOPSQL_LOW_CPU_UNCLEAR"
    loose = dataclasses.replace(th, top_sql_low_io_ratio=0.4)
    [g] = _low(C.collect_topsql(Runner([_row("mix1", 1000.0, 50.0)], io=[_io("mix1", 350.0)]), _opt(loose)))
    assert g.code == "WDR_TOPSQL_LOW_CPU"


def test_io_value_parsing():
    assert wdr_lowcpu._ms_to_us("55.69") == 55690                 # noqa: SLF001
    assert wdr_lowcpu._ms_to_us("") is None and wdr_lowcpu._ms_to_us(None) is None  # noqa: SLF001
    assert wdr_lowcpu._ms_to_us("-1") is None and wdr_lowcpu._ms_to_us("abc") is None  # noqa: SLF001
