"""首诊里出现事务中空闲的会话就记空闲事务超时、会话超时(v1.7.2 rc9,triage/idle_txn.py、pack._build_evidence、
evidence/idle_timeouts.py)。

机制:原来只在有锁链根会话时记这两个超时。空闲事务堆积、没有锁链的现场没记上,回答只好写「当前值本次未核对」。现在:
  · 带 state 列的会话行(锁链根会话、此刻会话采样、长事务分项)或连接构成按状态的计数里有事务中空闲的,就记;
    都没有不记;仍排在全部证据之后,原有证据编号不变;
  · 根因(标题、对象、机制、所引读数)涉及事务内空闲或长事务、而这两条没被引用时,写作素材单列「相关参数现值」,
    不进「正文禁提」;根因不涉及时照旧。
样例是手工构造的通用假名字。
"""
import pytest

from common.env_profile.schema import EnvProfile, ParamLayer
from common.evidence import EvidenceItem, EvidenceLedger, idle_timeouts, prepare_submission, render_writing_brief
from common.triage import idle_txn, pack, running_sql, time_model
from test_triage_r2_disposals_units import Runner
from test_triage_running_sql_units import _row

IDLE, SESSION = "idle_in_transaction_session_timeout", "session_timeout"
METRICS = {IDLE + "_seconds", SESSION + "_seconds"}
QUESTION = "应用那边的会话越积越多，帮我看看停在哪"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _profile():
    return EnvProfile(built_at="2026-12-18 10:00:00", param_layer=ParamLayer({"timeout": {IDLE: "0", SESSION: "0"}}))


# ── 认没认出事务中空闲 ────────────────────────────────────────────

def test_any_source_with_an_idle_transaction_counts():
    assert idle_txn.seen(rows=[{"state": "active"}, {"state": "idle in transaction"}])
    assert idle_txn.seen(rows=[{"state": "idle in transaction (aborted)"}])
    assert idle_txn.seen(facts=[{"breakdown": (("idle", 30), ("idle in transaction", 4))}])


def test_without_an_idle_transaction_nothing_counts():
    assert not idle_txn.seen()
    assert not idle_txn.seen(rows=[{"state": "active"}, {"state": "idle"}, {}])
    assert not idle_txn.seen(facts=[{"breakdown": (("idle", 30), ("idle in transaction", 0))},
                                    {"breakdown": (("acquire lock", 3),)}, {"summary": "别的"}])


def _evidence(idle):
    tm = time_model.TimeModelSummary(dominant_wait_class="CPU", dominant_pct=60.0, db_time_ms=50)
    return pack._build_evidence(tm, pack.LockChainSummary(), (), None, env_profile=_profile(), idle_txn=idle)


def test_seen_without_a_lock_chain_records_both_last_and_unseen_records_none():
    with_idle, without = _evidence(True), _evidence(False)
    assert {it.metric for it in with_idle[-2:]} == METRICS
    assert not {it.metric for it in without} & METRICS
    assert [it.id for it in with_idle][:len(without)] == [it.id for it in without], "原有证据编号不变"


def _triage(tmp_path, state):
    rows = [_row(700 + n, secs=600, state=state, status="none", event="none", app="order-app") for n in range(3)]
    return pack.collect_triage(Runner({}, rows), query_text=QUESTION, env_profile=_profile(),
                               kb_dir=tmp_path / "missing", detail_dir=tmp_path)


def test_the_session_sample_drives_it_end_to_end(tmp_path):
    assert METRICS <= {ev.metric for ev in _triage(tmp_path, "idle in transaction").evidence}
    assert not METRICS & {ev.metric for ev in _triage(tmp_path, "active").evidence}


# ── 写作素材 ──────────────────────────────────────────────────────

def _config(eid, name):
    return EvidenceItem(eid, "env.profile", "库级配置 %s = 0 秒（关闭）（个别会话可能单独设置）" % name,
                        category="configuration", metric=name + "_seconds", value=0, objects=(name,),
                        ts="2026-12-18 10:00:00")


def _ledger():
    stuck = EvidenceItem("E1", "record:gaussdb-health", "此刻，事务中空闲（按语句）：UPDATE s1.t_demo SET flag = $1 的 会话数 = 40",
                         category="Idle-in-Transaction by Statement", metric="会话数", value=40,
                         objects=("UPDATE s1.t_demo SET flag = $1",), ts="2026-12-18 10:01:00")
    stale = EvidenceItem("E2", "record:gaussdb-health", "此刻，统计信息：s1.t_other 的 修改行占比 = 45%",
                         category="Statistics", metric="修改行占比", value=45, objects=("s1.t_other",),
                         ts="2026-12-18 10:01:00")
    return EvidenceLedger("L", "demo", "demo｜openGauss 5.0.3，主库", query_text=QUESTION,
                          items=(stuck, stale, _config("E3", IDLE), _config("E4", SESSION)))


def _brief(title, eid):
    raw = {"status": "potential", "actions": [], "root_causes": [{
        "title": title, "primary_object": _ledger().by_id()[eid].objects[0], "evidence_ids": [eid],
        "missing": "缺应用侧的事务日志"}]}
    checked = prepare_submission(_ledger(), raw)
    assert checked.result.ok, checked.result.violations
    head, _, excluded = render_writing_brief(_ledger(), checked).partition("### 正文禁提")
    return head, excluded


def test_an_idle_transaction_root_shows_the_current_values():
    head, excluded = _brief("应用开了事务不提交，会话停在 idle in transaction", "E1")
    assert idle_timeouts.HEAD in head and "[E3]" in head and "[E4]" in head
    assert IDLE not in excluded and SESSION not in excluded


def test_an_unrelated_root_leaves_them_out():
    head, excluded = _brief("统计信息过旧，估算行数失真", "E2")
    assert idle_timeouts.HEAD not in head and "[E3]" not in head
    assert IDLE in excluded
