"""此刻采样的主导等待类不再一见锁边就判锁(common/triage/time_model.py、pack.py,1.6.1-r2)。

机制:有阻塞链时,实时时间模型原先一律把主导等待类定成锁等待,哪怕同次采样里等锁的只有一个、绝大多数会话在等读写。
现在等读写的活跃会话占一半以上、又比等锁的多时按 IO 判(零星几个不改判);锁链照样作独立候选,等锁占比照旧记在证据里。
样例是虚构的,不连库。
"""
import pytest

from common.triage import time_model
from test_triage_autovac_root_r2_units import _io_rows, _lock, _triage  # noqa: E402
from test_triage_autovac_root_units import _rows  # noqa: E402


def _derive(io_waiting, waiters=1):
    return time_model.derive_realtime_time_model(
        time_model.TimeModelSummary(), lock_edge_count=1, root_count=1, total_waiters=waiters, active_sessions=40,
        io_waiting=io_waiting)


@pytest.mark.parametrize("io_waiting, waiters, expected", [
    (30, 1, "IO_EVENT"),       # 等读写的占多数、远多于等锁的
    (20, 1, "IO_EVENT"),       # 刚好一半
    (3, 1, "LOCK_EVENT"),      # 零星几个等读写的(背景噪声)比等锁的多,也不改判
    (1, 1, "LOCK_EVENT"),
    (2, 30, "LOCK_EVENT"),
    (None, 1, "LOCK_EVENT"),   # 采样不完整、数不出来:照旧
])
def test_dominant_class_follows_the_larger_waiting_group(io_waiting, waiters, expected):
    tm = _derive(io_waiting, waiters)
    assert tm.source_kind == "derived" and tm.dominant_wait_class == expected
    assert tm.dominant_pct == round(100.0 * waiters / 40, 1)            # 等锁占比照旧


def test_io_majority_triage_keeps_the_lock_candidate_but_says_io(tmp_path):
    result = _triage(tmp_path, _io_rows())
    assert result.time_model.dominant_wait_class == "IO_EVENT"
    assert "only_dominant_wait_class:IO_EVENT" in result.stop_decision.triggered_rules
    lock = _lock(result)
    assert [c["candidate_id"] for c in result.candidate_causes] == [lock.id]


def test_lock_only_sample_still_says_lock(tmp_path):
    result = _triage(tmp_path, _rows())
    assert result.time_model.dominant_wait_class == "LOCK_EVENT"
