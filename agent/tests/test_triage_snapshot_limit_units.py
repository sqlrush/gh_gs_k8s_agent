"""首诊会话采样的行数上限(v1.6.1)。

首诊原先按 200 行取会话采样,采满 200 行就不知道漏了多少,「多少个活跃会话在等锁」放弃计数。
一个 190 多个会话的库时而取到 200 行,等锁占比这条证据和「原因已确证」的停止判定就时有时无;
会话多于 200 的库则一直没有。现在上限取 SNAPSHOT_LIMIT(1000 行,中间件单次结果集上限 10000),
采满上限仍放弃计数;长语句跟采用同一上限。采样行不逐行进输出,会话多时输出照样有上限。
"""
import json

import pytest

from common.evidence import ledger as eledger
from common.evidence.lock_scope import lock_sample_material
from common.triage import pack, running_sql, waiter_digest
from test_waiter_digest_units import DDL_SID, QUESTION, ROOT, _session, world  # noqa: E402


class Recorder:
    """按脚本名返回行,带 limit 的照中间件截前 limit 行;记下每次调用的参数。"""

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def run(self, name, values=None):
        self.calls.append((name, dict(values or {})))
        rows = self.rows.get(name, [])
        limit = (values or {}).get("limit")
        return rows[:int(limit)] if limit and name != "lockwait.chain" else rows


def _busy(n_waiters, idle_active=30):
    """n 个会话排在 DDL 后面,另有 idle_active 个在跑、不等锁的业务会话。"""
    rows = world(n_waiters)
    rows["emergency.snapshot_capture"] += [
        _session(str(150000000000000 + i), app="pay-svc", query="SELECT 1 FROM trade.t_pay WHERE id = $1",
                 block="0", age="0.2", status="none") for i in range(idle_active)]
    return rows


def _collect(tmp_path, rows, query=QUESTION):
    runner = Recorder(rows)
    result = pack.collect_triage(runner, query_text=query, kb_dir=tmp_path / "absent", detail_dir=tmp_path / "details")
    return runner, result


def _share(result):
    return next((e for e in result.evidence if e.metric == "realtime_lock_wait_ratio_pct"), None)


def test_the_limit_is_well_above_200_and_below_the_middleware_cap():
    assert 200 < pack.SNAPSHOT_LIMIT <= 10000


@pytest.mark.parametrize("n", [210, 600])
def test_more_than_200_sessions_still_give_the_lock_share_and_stop_explained(tmp_path, n):
    runner, result = _collect(tmp_path, _busy(n))
    snapshots = [values for name, values in runner.calls if name == "emergency.snapshot_capture"]
    assert snapshots and all(values == {"limit": pack.SNAPSHOT_LIMIT} for values in snapshots)
    sampled = n + 2 + 30
    assert sampled > 200
    share = _share(result)
    assert share is not None, [e.summary for e in result.evidence]
    assert share.summary.startswith("同次会话采样中 %d/%d 个活跃会话在等锁" % (n + 1, n + 1 + 30))
    assert ROOT in share.objects
    assert result.stop_decision.code == "STOP_EXPLAINED"


def test_a_full_sample_still_gives_up_counting(tmp_path, monkeypatch):
    monkeypatch.setattr(pack, "SNAPSHOT_LIMIT", 40)
    runner, result = _collect(tmp_path, _busy(60))
    assert ("emergency.snapshot_capture", {"limit": 40}) in runner.calls
    assert _share(result) is None
    assert result.time_model.realtime_active_sessions is None
    assert result.stop_decision.code != "STOP_EXPLAINED"


def test_the_long_statement_follow_up_samples_with_the_same_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)
    export = {"pid": "77", "sessionid": "77", "client_connection": "1", "datname": "coredb", "usename": "rpt_user",
              "app_name": "report-svc", "client_ip": "10.31.21.7", "state": "active", "wait_status": "wait io",
              "wait_event": "BufFileWrite", "lockmode": "", "block_sessionid": "0", "xact_sec": "620",
              "query_sec": "620", "unique_sql_id": "2786150043",
              "query_sample": "SELECT * FROM trade.t_transfer ORDER BY to_acct"}
    runner, _result = _collect(tmp_path, {"emergency.snapshot_capture": [export]}, query="磁盘 IO 打满了，谁在读写？")
    snapshots = [values for name, values in runner.calls if name == "emergency.snapshot_capture"]
    assert len(snapshots) == running_sql.SAMPLES
    assert all(values == {"limit": pack.SNAPSHOT_LIMIT} for values in snapshots)


def test_outputs_stay_bounded_when_hundreds_of_sessions_are_sampled(tmp_path):
    _runner, result = _collect(tmp_path, _busy(600))
    case = eledger.EvidenceLedger.from_dict(eledger.from_triage_pack(result, query_text=QUESTION).to_dict())
    chain = next(i for i in case.items if i.metric == "root_waiters")
    assert len(chain.waiter_statements) == 601
    assert all(s.get("query") for s in chain.waiter_statements)  # 1000 行以内的采样里每个等待方都有语句
    data = waiter_digest.compact_pack(result.to_dict())
    assert len(json.dumps(data, ensure_ascii=False, indent=2).encode()) <= waiter_digest.STDOUT_BUDGET_BYTES
    material = lock_sample_material(chain)
    assert waiter_digest.text_bytes(material) <= waiter_digest.MATERIAL_MAX_BYTES
    assert material[1].startswith("等待方会话 %s（ops-tool）" % DDL_SID)
    assert not any("pay-svc" in line for line in material)  # 不等锁的会话不进锁等待素材
