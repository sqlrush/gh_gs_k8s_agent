"""主库上卡在备机回放:日志生成速度没测时也给证据和登录备库的下一步(common/triage/replication.py,1.6.1-r2)。

机制:原先要日志生成速度测到了、写入大户也查过,才记「卡在备机回放」。首诊负载一高、剩余时间不够隔几秒取两次
xlog 位置,这条证据连同登录那台备库的引导整条不出,模型只看到复制分段。现在主导段是回放、又没查到写入大户就记,
速度没测、写入大户没来得及查都写明;时间只够一次查询时只查写入大户。
"""
import functools

import pytest

from common.env_profile import standby_probe
from common.grmp.safe_call import SafeResult
from common.triage import pack, replication
from test_triage_replay_conflict_units import Runner, _one, _primary_rows, _probe, _triage  # noqa: E402


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(replication, "_sleep", lambda _s: None)
    monkeypatch.setattr(standby_probe, "_current_conn", lambda: None)


def test_unmeasured_rate_still_gives_the_stuck_fact_and_the_login_step(tmp_path, monkeypatch):
    monkeypatch.setattr(replication, "WAL_SAMPLE_S", 1e6)        # 剩余时间永远不够隔几秒取两次位置
    probe = _probe({"192.0.2.2": "node_a", "192.0.2.3": "node_b"})
    monkeypatch.setattr(pack.trepl, "observe", functools.partial(replication.observe, probe=probe))
    runner, result = _triage(tmp_path, _primary_rows(), role="primary")
    assert replication.POSITION_SCRIPT not in runner.calls and replication.XLOG_SESSION_SCRIPT in runner.calls
    assert not any(ev.source == replication.RATE_SOURCE for ev in result.evidence)
    stuck = _one(result, replication.STUCK_SOURCE)
    for part in ("备库 node_b 的落后主要在备机回放段", replication.RATE_UNMEASURED, replication.WRITER_ABSENT,
                 "`--alias replica-b`"):
        assert part in stuck.summary, part
    stop = result.stop_decision
    assert (stop.should_stop, stop.reason) == (False, replication.stuck_next_step(stuck))


def test_no_time_for_the_writer_check_says_so_and_skips_the_lookup(monkeypatch):
    monkeypatch.setattr(standby_probe, "standby_alias_for", lambda *a, **k: pytest.fail("不该现查别名"))
    rows = _primary_rows()
    runner = Runner(rows)
    raw = {replication.PRIMARY_SCRIPT: SafeResult(script=replication.PRIMARY_SCRIPT, ok=True,
                                                  rows=tuple(rows[replication.PRIMARY_SCRIPT]))}
    skipped = []
    found = replication.observe(runner, raw, deadline=0.4, skipped=skipped, clock=lambda: 0.0, probe={})
    assert replication.XLOG_SESSION_SCRIPT not in runner.calls and "日志生成速度没测" in skipped[0]
    stuck = next(f for f in found if f["source"] == replication.STUCK_SOURCE)
    assert replication.RATE_UNMEASURED in stuck["summary"] and replication.WRITER_UNCHECKED in stuck["summary"]
    assert "--alias" not in stuck["summary"] and stuck["objects"] == ("node_b",)
