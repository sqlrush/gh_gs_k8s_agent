"""空闲事务超时、会话超时记进台账(v1.7.2 rc9,triage/time_model.add_session_timeouts)。

守这几条:
  · 照 lockwait_timeout 的写法记 idle_in_transaction_session_timeout(没带单位按 ms)与 session_timeout(没带单位按 s),
    值为 0 也记(写「关闭」),参数层里没有这一项的不记;
  · 首诊有锁链根会话时才记,排在全部证据之后,原有证据编号不变;
  · 事务内空闲的根会话候选随锁等待超时一并挂上这两条(写作素材里就有现值,不写「本次未核对」),别的根会话不挂;
  · 证据门把它们当配置上限:放在 evidence_ids 里不算别的对象的读数,放进确证条件照旧退回。
样例是手工构造的,对象名与取值与任何回放场景无关。
"""
from common.env_profile.schema import EnvProfile, ParamLayer
from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
from common.evidence.grounding import recorded_summary
from common.triage import pack, time_model
from common.triage.candidates import candidate_causes

IDLE, SESSION = "idle_in_transaction_session_timeout", "session_timeout"


def _profile(values, nondefault=()):
    return EnvProfile(built_at="2026-12-18 10:00:00", param_layer=ParamLayer({"timeout": dict(values)},
                                                                            nondefault_params=tuple(nondefault)))


def _recorded(profile):
    rows = []
    time_model.add_session_timeouts(lambda source, category, summary, **kw: rows.append((source, summary, kw)), profile)
    return rows


def test_both_timeouts_are_recorded_and_zero_means_off():
    rows = _recorded(_profile({IDLE: "0", SESSION: "10min"}))
    assert [(kw["metric"], kw["value"], kw["objects"]) for _s, _t, kw in rows] == [
        (IDLE + "_seconds", 0, (IDLE,)), (SESSION + "_seconds", 600, (SESSION,))]
    assert all(source == "env.profile" for source, _t, _kw in rows)
    assert "idle_in_transaction_session_timeout = 0 秒（关闭）" in rows[0][1]
    assert "session_timeout = 600 秒" in rows[1][1] and "关闭" not in rows[1][1]


def test_unitless_values_use_each_parameters_own_unit():
    rows = _recorded(_profile({IDLE: "30000", SESSION: "45"}))
    assert [kw["value"] for _s, _t, kw in rows] == [30, 45]


def test_missing_parameters_or_profile_record_nothing():
    assert [kw["metric"] for _s, _t, kw in _recorded(_profile({IDLE: "0"}))] == [IDLE + "_seconds"]
    assert _recorded(_profile({})) == [] and _recorded(EnvProfile()) == []
    assert _recorded(_profile({IDLE: "不是数字"})) == []


def test_the_recorded_summary_reads_back_the_same_wording():
    (source, summary, kw), = _recorded(_profile({IDLE: "0"}))
    item = EvidenceItem("E9", source, summary, metric=kw["metric"], value=kw["value"], objects=kw["objects"])
    assert recorded_summary(item) == summary


def _lock_evidence(profile, with_root=True):
    root = {"pid": 1, "sessionid": 1, "app_name": "batch", "state": "idle in transaction", "waiters": 3}
    locks = pack.LockChainSummary(edge_count=1, root_sessions=(root,)) if with_root else pack.LockChainSummary()
    tm = time_model.TimeModelSummary(dominant_wait_class="LOCK_EVENT", dominant_pct=60.0, db_time_ms=50)
    return pack._build_evidence(tm, locks, (), None, env_profile=profile)


def test_they_come_last_with_a_lock_root_and_not_at_all_without_one():
    profile = _profile({"lockwait_timeout": "1200000ms", IDLE: "0", SESSION: "0"})
    items = _lock_evidence(profile)
    metrics = [it.metric for it in items]
    assert metrics[-2:] == [IDLE + "_seconds", SESSION + "_seconds"]
    before = [it.id for it in _lock_evidence(_profile({"lockwait_timeout": "1200000ms"}))]
    assert [it.id for it in items][:len(before)] == before, "原有证据编号不变"
    without_root = {it.metric for it in _lock_evidence(profile, with_root=False)}
    assert not without_root & {IDLE + "_seconds", SESSION + "_seconds"}


# ── 候选与证据门 ──────────────────────────────────────────────────

def _config(eid, name, value):
    summary = "库级配置 %s = %g 秒%s（个别会话可能单独设置）" % (name, value, "（关闭）" if value == 0 else "")
    return EvidenceItem(eid, "env.profile", summary, category="configuration", metric=name + "_seconds", value=value,
                        objects=(name,), ts="2026-12-18 10:00:00")


def _ledger(state="idle in transaction"):
    root = EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 731(batch, state=%s，事务已持续 30.0s) 挡住 40 个等待会话" % state,
                        metric="root_waiters", value=40, objects=("731", "batch"))
    items = (root, _config("E2", "lockwait_timeout", 1200), _config("E3", IDLE, 0), _config("E4", SESSION, 0))
    return EvidenceLedger("L", "demo", "demo｜openGauss 5.0.3，主库", items=items, query_text="更新卡住")


def _candidate(ledger):
    return next(c for c in candidate_causes(ledger.items, query_text=ledger.query_text) if c["candidate_id"] == "E1")


def test_an_idle_transaction_root_carries_both_timeouts_and_another_root_does_not():
    assert _candidate(_ledger())["evidence_ids"][:4] == ["E1", "E2", "E3", "E4"]
    active = _candidate(_ledger(state="active"))["evidence_ids"]
    assert "E2" in active and "E3" not in active and "E4" not in active


def test_the_gate_takes_them_as_configuration_and_the_brief_shows_the_values():
    ledger = _ledger()
    result = prepare_submission(ledger, {"status": "confirmed", "root_causes": [{"candidate_id": "E1"}], "actions": []})
    assert result.result.ok, result.result.violations
    root, = result.judgment.confirmed_root_causes()
    assert {"E3", "E4"} <= set(root.evidence_ids)
    facts = render_writing_brief(ledger, result).split("### 正文禁提")[0]
    assert "idle_in_transaction_session_timeout = 0 秒（关闭）" in facts and "session_timeout = 0 秒（关闭）" in facts


def test_a_timeout_cited_as_a_condition_is_still_returned():
    raw = {"status": "confirmed", "actions": [], "root_causes": [{
        "title": "空闲事务持锁阻塞后续请求", "primary_object": "pid=731", "evidence_ids": ["E1", "E3"],
        "confirm_check": {"exists_ids": ["E1", "E3"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"],
                          "chain_closed_ids": ["E1"]}}]}
    result = prepare_submission(_ledger(), raw)
    assert not result.result.ok
    assert any("E3 是配置上限" in v.message for v in result.result.violations)
