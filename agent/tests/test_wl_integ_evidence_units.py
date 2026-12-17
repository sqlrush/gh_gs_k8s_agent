"""白名单申请(三级取数)接进诊断台账与证据门(v1.7.1,wl-integrate)。

守这几条:
  · attach 把 propose 的输出写进台账的待补证据节(类型 whitelist_proposal),按编号去重;ids_in 读得回来;
    编号、SQL 不合格时抛错(调用方如实报,不吞);没有申请的台账落盘与 1.7.0 逐字节一致(不出现 wl_proposals 键);
  · 证据门:判断里写到的申请编号必须在本问题台账里,否则退回(gate5.fake_wl_proposal);
  · 写作素材末尾原样带上申请区块(写作请求只看素材),截止兜底与写作后备正文也带编号与 SQL;没有申请时素材不变。
"""
import json
from dataclasses import replace

import pytest

from common.evidence import gate, load_ledger, save_ledger, wl_proposals
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive, render_writing_views
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission
from common.evidence.public_answer import render_public_answer

PID = "P-20261216-3f9a2c"
SQL = ("SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock\n"
       "FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}'")
BLOCK = ("### 建议加入白名单的 SQL（申请编号 %s）\n\n**为什么需要**\n- 现在缺什么：备库查询是否因冲突被取消\n\n"
         "**SQL**（只读；`{{ }}` 为参数）\n```sql\n%s\n```\n\n**登记语句**\n```sql\nINSERT INTO grmp.script_config (id) VALUES (1);\n```"
         % (PID, SQL))


def _proposal(pid=PID, **extra):
    return {"proposal_id": pid, "status": "new", "script_name": "ext.conflicts_3f9a2c", "sql": SQL,
            "params": [{"name": "db_name", "type": "String", "description": "库名", "example": "orders"}],
            "purpose": "看备库冲突取消次数", "gap": "备库查询是否因冲突被取消", "decides": "confl_snapshot 增加说明快照冲突",
            "impact": "潜在根因可升为确证", "exec_db": "postgres", "precheck": {"status": "passed", "detail": ""},
            "dml": "INSERT INTO grmp.script_config (id) VALUES (1);", "answer_block": BLOCK.replace(PID, pid), **extra}


def _ledger(**kw):
    item = EvidenceItem(id="E1", source="triage.replication", summary="备库回放延迟 14:05 起升高到 35 秒",
                        category="replication", metric="replay_lag_s", value=35, objects=("备库",))
    return EvidenceLedger(ledger_id="20261216-140500-abcdefabcdef", instance_key="inst__db", env_summary="测试实例",
                          items=(item,), **kw)


def test_attach_writes_the_pending_section_and_ids_in_reads_it_back(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    path = str(save_ledger(_ledger()))
    assert "wl_proposals" not in json.loads(open(path, encoding="utf-8").read()), "没有申请的台账不出现这个键"
    wl_proposals.attach(path, _proposal())
    wl_proposals.attach(path, _proposal(purpose="改了用途"))          # 同一编号再报一次:以新的为准,不重复
    assert wl_proposals.ids_in(path) == {PID}
    (entry,) = load_ledger(path).wl_proposals
    assert entry["type"] == wl_proposals.KIND and entry["purpose"] == "改了用途"
    assert entry["missing"] == entry["gap"] and entry["sql"] == SQL and entry["params"][0]["name"] == "db_name"
    assert load_ledger(path).items == _ledger().items, "申请不进证据条目"


@pytest.mark.parametrize("bad", [{"proposal_id": "P-1", "sql": "SELECT 1"}, {"proposal_id": PID, "sql": " "},
                                 ["不是对象"]])
def test_attach_refuses_malformed_proposals(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    path = str(save_ledger(_ledger()))
    with pytest.raises(ValueError):
        wl_proposals.attach(path, bad)
    assert wl_proposals.ids_in(path) == set()


def test_attach_reports_a_missing_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    with pytest.raises((OSError, ValueError)):
        wl_proposals.attach(str(tmp_path / "nope.json"), _proposal())


def test_ledger_round_trip_keeps_the_section_and_is_unchanged_without_it():
    plain = _ledger()
    assert "wl_proposals" not in plain.to_dict()
    with_one = replace(plain, wl_proposals=(wl_proposals.entry_of(_proposal()),))
    again = EvidenceLedger.from_dict(json.loads(json.dumps(with_one.to_dict())))
    assert again.wl_proposals == with_one.wl_proposals and wl_proposals.ids_of(again) == {PID}


def test_merge_caps_the_number_of_proposals():
    entries = tuple(wl_proposals.entry_of(_proposal("P-20261216-%06x" % i)) for i in range(wl_proposals.MAX_PER_LEDGER))
    with pytest.raises(ValueError):
        wl_proposals.merged(entries, wl_proposals.entry_of(_proposal("P-20261216-ffffff")))
    assert len(wl_proposals.merged(entries, entries[0])) == wl_proposals.MAX_PER_LEDGER


def _inconclusive(missing):
    return StructuredJudgment.from_dict({"status": "inconclusive", "inconclusive": {
        "confirmed_so_far": "备库回放延迟 35 秒（E1）", "missing_evidence": missing, "next_step": "导入白名单后再查"}})


def test_gate_sends_back_a_proposal_id_that_is_not_in_the_ledger():
    judgment = _inconclusive("还缺备库冲突计数，已申请 %s" % PID)
    rules = [v.rule for v in gate.validate(_ledger(), judgment).violations]
    assert "gate5.fake_wl_proposal" in rules
    known = replace(_ledger(), wl_proposals=(wl_proposals.entry_of(_proposal()),))
    assert "gate5.fake_wl_proposal" not in [v.rule for v in gate.validate(known, judgment).violations]
    assert wl_proposals.gate_errors(_ledger(), _inconclusive("还缺备库冲突计数")) == []


def test_degraded_fallback_carries_the_proposal_block_and_is_unchanged_without_one():
    plain = render_degraded_inconclusive(_ledger(), reason="采集时间已到")
    assert "建议加入白名单的 SQL" not in plain
    with_one = render_degraded_inconclusive(replace(_ledger(), wl_proposals=(wl_proposals.entry_of(_proposal()),)),
                                            reason="采集时间已到")
    assert with_one.startswith(plain.rstrip("\n")) and wl_proposals.FALLBACK_NOTE in with_one
    assert "申请编号 %s" % PID in with_one and "confl_snapshot" in with_one


def test_a_block_without_a_matching_heading_falls_back_to_id_and_purpose():
    entry = wl_proposals.entry_of(_proposal(answer_block="随便写的一段"))
    (block,) = wl_proposals.answer_blocks(replace(_ledger(), wl_proposals=(entry,)))
    assert wl_proposals.heading_ids(block) == [PID] and "看备库冲突取消次数" in block and "SELECT" not in block


def test_writing_material_ends_with_the_proposal_blocks(tmp_path):
    from test_writing_relayed_facts_units import _ledger as triage_ledger
    ledger, _ = triage_ledger(tmp_path)
    plain = prepare_submission(ledger, {"status": "inconclusive"})
    assert plain.result.ok, plain.result.violations
    _, sections = render_writing_views(ledger, plain)
    assert len(sections) == 2, "没有申请时素材与 1.7.0 相同"
    known = replace(ledger, wl_proposals=(wl_proposals.entry_of(_proposal()),))
    checked = prepare_submission(known, {"status": "inconclusive"})
    assert checked.result.ok, checked.result.violations
    md, (facts, instructions, proposals) = render_writing_views(known, checked)
    assert proposals.startswith(wl_proposals.MATERIAL_TITLE) and BLOCK in proposals, "SQL 原样,不经指标改写"
    assert wl_proposals.MATERIAL_RULE in instructions and md.rstrip("\n").endswith(proposals)
    assert render_public_answer(checked).endswith(BLOCK), "写作失败时的后备正文同样带上"
