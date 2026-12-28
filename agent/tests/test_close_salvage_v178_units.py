"""v1.7.8 收口挽救(close_salvage):证据门退回项混着知识库说明、个别处置时,收口不再把整份判断换成「还不能确定根因」。

复现(2026-12-26 58 题对比轮,1.7.7):H-WLC-01-loop__hW3CPNm 交的已确证根因(序列落后于表最大键值,#8021 实测)
在 118 秒提交,剩余时间不够再改一次,收口回调 DefectCloseOut → potential_fallback → precedent_waiver 都不过
(先例的说明写法退回,混着别的退回项),最终答复是 311 字的「当前还不能确定根因」。名称、指标都是合成输入。
"""
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, prepare_submission
from common.evidence.close_salvage import DROPPED_ACTION, KB_NEUTRAL_REASON
from common.evidence.submission import DefectCloseOut, salvage_submission

CASE = "S3-20240102-APP-未提交事务阻塞变更并耗尽连接"
CHAIN = "关键读数:阻塞链有三层,业务会话 → 等 AccessExclusiveLock 的 DDL 会话 → idle in transaction 会话。"


@pytest.fixture
def ledger():
    return EvidenceLedger(
        ledger_id="L-v178", instance_key="test", env_summary="测试主库",
        eval_window={"begin": "09:10", "end": "09:18"},
        items=(
            EvidenceItem("E1", "事务中空闲按语句归并", "UPDATE app.orders 之后事务中空闲的会话 79 个",
                         category="session", objects=("app.orders",), metric="sessions", value=79,
                         contribution_pct=86.8, ts="09:13:27"),
            EvidenceItem("E2", "事务中空闲按语句归并", "同一类近 10 分钟新开 19 个,导致连接持续上涨", category="session",
                         objects=("app.orders",), metric="opened_10m", value=19, ts="09:13:27"),
            EvidenceItem("E3", "前台采样", "本次前台采样:活跃会话 80 个,等锁会话 0 个", category="session",
                         metric="waiting_sessions", value=0),
        ),
    )


def _root():
    return {"id": "R1", "title": "app.orders 更新后事务不提交", "primary_object": "app.orders",
            "app_view": "连接越来越多", "db_mechanism": "事务中空闲的会话大多停在同一类更新之后",
            "impact": "79 个会话", "evidence_ids": ["E1", "E2"], "confirm_check": {
                "exists_ids": ["E1"], "time_match_ids": ["E2"], "magnitude_ids": ["E1"], "chain_closed_ids": ["E1", "E2"]}}


GOOD_ACTION = {"root_cause_id": "R1", "priority": "P1", "text": "联系应用修正事务边界、及时提交",
               "target": "app.orders", "evidence_ids": ["E1"], "why": "事务不提交使会话堆积",
               "verify": "复查事务中空闲会话数", "risk_reason": "只改应用侧事务边界", "manual": True}
# 处置正文写了系统 SQL:证据门硬退回(gate3.no_sys_sql),单独去掉这一条即可
BAD_ACTION = {"root_cause_id": "R1", "priority": "P0", "text": "执行 SELECT pg_terminate_backend(pid) 结束这些会话",
              "target": "app.orders", "evidence_ids": ["E1"], "why": "会话堆积", "verify": "复查会话数", "manual": True}


def _precedent(**fields):
    return {"id": CASE, "title": "未提交事务阻塞变更并耗尽连接", "primary_factor": "空闲事务持锁,变更等锁",
            "score": 0.84, "conclusion": "已确认", "distinguishing_evidence": CHAIN, **fields}


def _submit(ledger, judgment):
    return prepare_submission(ledger, StructuredJudgment.from_dict(judgment))


def _rules(sub):
    return {v.rule for v in sub.result.violations}


def test_mixed_precedent_and_bad_action_is_salvaged_not_degraded(ledger):
    """复现:先例没说清(gate4.precedent_not_adopted)+ 一条处置写了系统 SQL。1.7.7 的收口回调返回 None(整份降级)。"""
    cased = replace(ledger, kb_hits={"precedents": [_precedent()]})
    judgment = {"status": "confirmed", "root_causes": [_root()], "actions": [GOOD_ACTION, BAD_ACTION],
                "kb_adoption": {"precedent_matched": False, "precedent_note": "先例与本次不同"}}
    first = _submit(cased, judgment)
    assert not first.result.ok and {"gate4.precedent_not_adopted", "gate3.no_sys_sql"} <= _rules(first)

    rescued = DefectCloseOut(cased, first)()

    assert rescued is not None and rescued.result.ok
    assert rescued.judgment.status == "confirmed"                     # 确证条件已齐,不降级
    assert [a.text for a in rescued.judgment.actions] == [GOOD_ACTION["text"]]
    assert CASE in rescued.judgment.kb_adoption.unresolved_precedent_ids
    assert any(c.reason == DROPPED_ACTION for c in rescued.corrections)


def test_bad_precedent_declaration_is_neutralized(ledger):
    """声明匹配先例却没给编号(gate4.precedent_id,不是「先例没采用」):原来 precedent_waiver 不管,整份降级。"""
    judgment = {"status": "confirmed", "root_causes": [_root()], "actions": [GOOD_ACTION],
                "kb_adoption": {"precedent_matched": True, "precedent_note": "与历史案例一致"}}
    first = _submit(ledger, judgment)
    assert "gate4.precedent_id" in _rules(first)

    rescued = DefectCloseOut(ledger, first)()

    assert rescued is not None and rescued.result.ok
    assert rescued.judgment.kb_adoption.precedent_matched is False
    assert rescued.judgment.root_causes[0].title == "app.orders 更新后事务不提交"
    assert any(c.reason == KB_NEUTRAL_REASON for c in rescued.corrections)


def test_root_without_measured_support_is_not_rescued(ledger):
    """只删不加:根因引的编号台账里没有,删减救不回来,照旧返回 None(调用方按「还不能确定根因」收口)。"""
    root = {**_root(), "evidence_ids": ["E9"], "confirm_check": {"exists_ids": ["E9"], "time_match_ids": ["E9"],
                                                                 "magnitude_ids": ["E9"], "chain_closed_ids": ["E9"]}}
    first = _submit(ledger, {"status": "confirmed", "root_causes": [root], "actions": [GOOD_ACTION]})
    assert not first.result.ok
    assert salvage_submission(ledger, first) is None


def test_only_the_unsupported_root_is_dropped(ledger):
    """两个根因,一个引的编号台账里没有:去掉这个(连同挂在它上面的处置),保留有实测的那个。"""
    bogus = {"id": "R2", "title": "app.audit 写放大", "primary_object": "app.audit", "app_view": "写入变慢",
             "db_mechanism": "审计表写放大", "evidence_ids": ["E9"],
             "confirm_check": {"exists_ids": ["E9"], "time_match_ids": ["E9"], "magnitude_ids": ["E9"],
                               "chain_closed_ids": ["E9"]}}
    other = {**GOOD_ACTION, "root_cause_id": "R2", "text": "联系应用核对审计写入", "target": "app.audit",
             "evidence_ids": ["E9"]}
    first = _submit(ledger, {"status": "confirmed", "root_causes": [_root(), bogus], "actions": [GOOD_ACTION, other]})
    assert not first.result.ok

    rescued = salvage_submission(ledger, first)

    assert rescued is not None and rescued.result.ok
    assert [r.id for r in rescued.judgment.root_causes] == ["R1"]
    assert all(a.root_cause_id == "R1" for a in rescued.judgment.actions)


def test_inconclusive_is_left_alone(ledger):
    first = _submit(ledger, {"status": "inconclusive", "inconclusive": {"confirmed_so_far": "", "missing_evidence": "",
                                                                         "next_step": ""}})
    assert salvage_submission(ledger, first) is None


# ---- 退回时的备选包(diagnose.py _backup_pack)与发布(deferred.publish) ----

def _diagnose():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_v178", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backup_pack_carries_the_salvaged_judgment(ledger):
    cased = replace(ledger, kb_hits={"precedents": [_precedent()]})
    judgment = {"status": "confirmed", "root_causes": [_root()], "actions": [GOOD_ACTION, BAD_ACTION],
                "kb_adoption": {"precedent_matched": False, "precedent_note": "先例与本次不同"}}
    first = _submit(cased, judgment)
    pack = _diagnose()._backup_pack(cased, first.result.violations, "首诊采集时间已到", DefectCloseOut(cased, first))
    assert pack.degraded is False and pack.status == "confirmed"
    assert "app.orders" in pack.rendered_markdown and "还不能确定根因" not in pack.rendered_markdown
    assert "pg_terminate_backend" not in pack.rendered_markdown


def test_backup_pack_stays_inconclusive_when_nothing_can_be_rescued(ledger):
    root = {**_root(), "evidence_ids": ["E9"], "confirm_check": {"exists_ids": ["E9"], "time_match_ids": ["E9"],
                                                                 "magnitude_ids": ["E9"], "chain_closed_ids": ["E9"]}}
    first = _submit(ledger, {"status": "confirmed", "root_causes": [root]})
    pack = _diagnose()._backup_pack(ledger, first.result.violations, "首诊采集时间已到", DefectCloseOut(ledger, first))
    assert pack.degraded is True and pack.status == "inconclusive"


def test_publish_accepts_salvaged_pack_but_not_one_without_judgment(ledger, tmp_path, monkeypatch):
    from common.evidence import deferred
    from common.evidence.pack import build_pack
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))          # 结论包落盘目录(common/config.py state_dir)
    monkeypatch.delenv("GDAA_HOME", raising=False)
    rescued = salvage_submission(ledger, _submit(ledger, {
        "status": "confirmed", "root_causes": [_root()], "actions": [GOOD_ACTION],
        "kb_adoption": {"precedent_matched": True, "precedent_note": "与历史案例一致"}}))
    good = build_pack(ledger, "已确证:app.orders 更新后事务不提交", judgment=rescued.judgment)
    deferred.publish(json.loads(json.dumps(good.to_dict(), ensure_ascii=False)))
    bare = replace(good, judgment=None)
    with pytest.raises(ValueError):
        deferred.publish(json.loads(json.dumps(bare.to_dict(), ensure_ascii=False)))


def test_plugin_accepts_salvaged_backup_status():
    plugin = Path(__file__).resolve().parents[2] / "docker/opencode-plugins/diagnosis-turn.js"
    source = r"""
import assert from "node:assert/strict"
const {backupStatus} = await import(process.argv[2])
assert.equal(backupStatus({degraded: true, status: "inconclusive"}), true)
assert.equal(backupStatus({degraded: false, status: "confirmed", judgment: {status: "confirmed"}}), true)
assert.equal(backupStatus({degraded: false, status: "potential", judgment: {status: "potential"}}), true)
assert.equal(backupStatus({degraded: false, status: "confirmed"}), false)
assert.equal(backupStatus({degraded: true, status: "confirmed", judgment: {}}), false)
assert.equal(backupStatus({degraded: false, status: "inconclusive", judgment: {}}), false)
"""
    result = subprocess.run(["node", "--input-type=module", "-", plugin.as_uri()], input=source, text=True,
                            capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


# ---- 先例没说清只退回一次(waive_repeated_precedents) ----

def test_precedent_rejection_only_once(ledger):
    """H-WLC-02-loop__Pk2x9Tt:两次都只因先例退回,第三次赶在截止后被插件收口。第二次起不再因先例单独退回。"""
    from common.evidence.submission import waive_repeated_precedents
    cased = replace(ledger, kb_hits={"precedents": [_precedent()]})
    raw = {"status": "confirmed", "root_causes": [_root()], "actions": [GOOD_ACTION],
           "kb_adoption": {"precedent_matched": False, "precedent_note": "先例与本次不同"}}
    first = prepare_submission(cased, raw)
    assert _rules(first) == {"gate4.precedent_not_adopted"}
    assert waive_repeated_precedents(cased, first, raw) is first                 # 第一次照旧退回
    again = replace(cased, retry_count=1)
    second = waive_repeated_precedents(again, prepare_submission(again, raw), raw)
    assert second.result.ok
    assert CASE in second.judgment.kb_adoption.unresolved_precedent_ids


def test_repeat_waiver_keeps_other_violations(ledger):
    from common.evidence.submission import waive_repeated_precedents
    cased = replace(ledger, kb_hits={"precedents": [_precedent()]}, retry_count=1)
    raw = {"status": "confirmed", "root_causes": [_root()], "actions": [GOOD_ACTION, BAD_ACTION],
           "kb_adoption": {"precedent_matched": False, "precedent_note": "先例与本次不同"}}
    second = waive_repeated_precedents(cased, prepare_submission(cased, raw), raw)
    assert not second.result.ok and "gate3.no_sys_sql" in _rules(second)
    assert "gate4.precedent_not_adopted" not in _rules(second)
