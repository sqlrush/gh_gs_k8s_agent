"""巡检异常的处置被证据门整条退回的几处放宽(v1.7.8 health_disposal / status_material / inspect_gate)。

现场(1.7.7):模型照「生产变更写齐五项」在 health_issues.action 里写了复核、评估、深调、回退这类分句,证据门逐句认,
有一句对不上就整条不采用,再在三处各报一次;三次修正机会用完收口,级别压到 P2:
  · 「并使用 gaussdb-sqltune 深调[需人工执行]」「核查……」「评估……」:只读动作,_READ 不认;
  · 「还需要就保留」:健康检查给的处置原话,没有变更动词时不查原话;
  · 「核查 pg_default ……，必要时经审批评估扩容」:承接上一句的对象,本句没点名就不认;
  · 「确认后由 DBA 断开会话」:前置条件要求「确认」与「后」之间至少两个字,也不跨分号;
  · 「……后提交或断开会话 pid 140226871195392」:前置条件、对象都齐,只差「由 DBA」(H-INS-09 BfqnhJe 最后一次提交只差这一处);
  · 「后续在应用侧确保异常路径及时回滚」:一句对不上,整条(含合格的断开会话)都不采用;
  · 同一条被清空的处置报 gate3.health_action_unadopted、gate3.empty_text、inspect.action_form 三次;
  · 「LWLOCK_EVENT 等待占比偏高」里的 LOCK 触发「锁与 CPU」混淆对。
钉住每一处放宽,并配「照旧拦」:删除、清理、强杀、结束会话缺前置条件或缺人工执行的照旧退回;对不上的分句里有高风险动作时
不做逐句取舍;全部对不上照旧清空并退回;写得不具体的 P0/P1 处置照报 inspect.action_form;行锁、CPU 的真实命中照旧要求表态。
夹具 fixtures/v177/inspect_disposal:三次巡检的台账与当时提交的判断(judgmentN.json 是第 N 次 render)。"""
import json
import pathlib

import pytest

from common.evidence import corrections, grounding, health_disposal, inspect_gate
from common.evidence.ledger import EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission
from common.inspect import submit_block

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_disposal"


@pytest.fixture(autouse=True)
def _no_kb(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))


def _ledger(name):
    return EvidenceLedger.from_dict(json.loads((FIXTURES / name / "ledger.json").read_text(encoding="utf-8")))


def _raw(name, nth):
    return json.loads((FIXTURES / name / ("judgment%d.json" % nth)).read_text(encoding="utf-8"))


def _rows(ledger, *ids):
    return grounding.entries(ids, ledger)


def _fields(submission):
    return {v.field for v in submission.result.violations}


INS09, INS02, INS08 = "ins09_BfqnhJe", "ins02_d7X7SqA", "ins08_fZgcLYC"


# ---------------------------------------------------------------- 1. 只读动作

@pytest.mark.parametrize("clause", [
    "并使用 gaussdb-sqltune 深调[需人工执行]",
    "核查业务是否在事务内执行外部调用或异常路径未回滚",
    "复核复制槽的保留量",
    "复验全量备份可用",
    "验证告警已消除",
    "跟踪等待事件占比",
    "并关注历史大表与复制槽 WAL 占用",
    "分析等待事件细项",
    "使用 gaussdb-sqltune 与 gaussdb-sqlfetch 定位慢 SQL 的全文与执行计划",
    "使用 gaussdb-waitevent 下钻具体 LWLock 子事件",
    "评估是否需要补充索引",
])
def test_read_only_words_count_as_review(clause):
    assert health_disposal._kind(clause, [], []) == "read"


def test_deep_tuning_clause_no_longer_rejects_the_slow_sql_issue():
    """H-INS-08 fZgcLYC 第 3 次提交只差 [3] 的「并使用 gaussdb-sqltune 深调[需人工执行]」。"""
    got = prepare_submission(_ledger(INS08), _raw(INS08, 3))
    assert got.result.ok, [(v.rule, v.field) for v in got.result.violations]
    assert "gaussdb-sqltune 深调" in got.judgment.health_issues[3].action


def test_review_followed_by_manual_only_is_still_a_review():
    """「复查……。需人工执行」:单独一句「需人工执行」原来让整条不算纯复查;照旧拦:只有「需人工执行」不算处置。"""
    ledger = _ledger(INS09)
    rows = _rows(ledger, "E15", "E27")
    assert health_disposal.accepted("复查复制槽 cdc_slot 的保留量。需人工执行", rows)
    assert not health_disposal.accepted("需人工执行", rows)
    assert not health_disposal.accepted("需人工执行：", rows)


@pytest.mark.parametrize("text", [
    "评估后删除复制槽 cdc_slot（需人工执行）",
    "分析后由 DBA 清理复制槽 cdc_slot",
])
def test_read_words_do_not_cover_a_risky_action(text):
    """照旧拦:带删除、清理的分句不因带了「评估 / 分析」就算复查,缺「确认……后」照旧退回。"""
    ledger = _ledger(INS09)
    rows = _rows(ledger, "E15", "E27")
    assert health_disposal._kind(text, rows, health_disposal.disposal_steps(rows)) == "disposal"
    assert "前置条件" in health_disposal.problem(text, rows)
    assert not health_disposal.accepted(text, rows)


# ---------------------------------------------------------------- 2. 健康检查的处置原话

def test_disposal_wording_copied_from_the_health_check_is_accepted():
    ledger, raw = _ledger(INS02), _raw(INS02, 4)
    issue = raw["health_issues"][0]
    rows = _rows(ledger, *issue["evidence_ids"])
    steps = health_disposal.disposal_steps(rows)
    assert health_disposal._kind("还需要就保留", rows, steps) == "disposal"
    assert health_disposal.accepted(issue["action"], rows)


def test_a_short_fragment_of_the_wording_is_not_the_wording():
    """照旧拦:两三个字的片段(「保留」)碰巧落在原话里不算照抄。"""
    ledger = _ledger(INS02)
    rows = _rows(ledger, "E27")
    assert health_disposal._kind("保留", rows, health_disposal.disposal_steps(rows)) == ""


# ---------------------------------------------------------------- 3. 指代承接

def test_a_change_clause_may_refer_back_to_the_object_just_named():
    ledger = _ledger(INS02)
    rows = _rows(ledger, "E28", "E19")
    text = "核查 pg_default 内大表增长趋势与历史数据归档策略，必要时经审批评估扩容（需人工执行）"
    parts = health_disposal._parts(text)
    assert health_disposal._kinds(parts, rows, []) == ["read", "disposal"]
    assert health_disposal.accepted(text, rows)


@pytest.mark.parametrize("text", [
    "必要时经审批评估扩容，核查 pg_default 内大表增长趋势",              # 先写动作、后点名:没有可承接的对象
    "确认 pg_default 的历史数据已归档后，由 DBA 清理（需人工执行）",       # 高风险动作仍要本句点名
])
def test_reference_does_not_cover_a_clause_without_an_object_before_it_or_a_risky_one(text):
    ledger = _ledger(INS02)
    rows = _rows(ledger, "E28", "E19")
    assert "" in health_disposal._kinds(health_disposal._parts(text), rows, [])
    assert not health_disposal.accepted(text, rows)


# ---------------------------------------------------------------- 4. 前置条件

@pytest.mark.parametrize("text", [
    "确认后由 DBA 断开会话 140226871195392（需人工执行）",
    "先确认下游已停用复制槽 cdc_slot；之后由 DBA 删除复制槽 cdc_slot（需人工执行）",
])
def test_precondition_may_be_short_or_span_one_semicolon(text):
    ledger = _ledger(INS09)
    assert health_disposal.problem(text, _rows(ledger, "E14", "E15", "E27")) == ""


@pytest.mark.parametrize("text", [
    "由 DBA 删除复制槽 cdc_slot（需人工执行）",
    "核查后由 DBA 断开会话 140226871195392",
    "确认下游；查看保留量；之后由 DBA 删除复制槽 cdc_slot（需人工执行）",     # 跨两个分号不算
])
def test_risky_action_without_a_precondition_is_still_rejected(text):
    ledger = _ledger(INS09)
    assert "前置条件" in health_disposal.problem(text, _rows(ledger, "E14", "E15", "E27"))


# ---------------------------------------------------------------- 5. 结束会话补「由 DBA」

def test_session_end_missing_only_the_dba_gets_it_filled_in():
    """H-INS-09 BfqnhJe 第 3 次提交只差 [2] 断开会话缺「由 DBA」:补上(只加限制),记进修正说明,不退回。"""
    got = prepare_submission(_ledger(INS09), _raw(INS09, 3))
    assert got.result.ok, [(v.rule, v.field, v.message[:60]) for v in got.result.violations]
    action = got.judgment.health_issues[2].action
    assert "断开会话 pid 140226871195392" + health_disposal.DBA_CLAUSE in action
    notes = [c for c in got.corrections if c.field == "health_issues[2].action"]
    assert [(c.original, c.replacement, c.reason) for c in notes] == [
        ("", health_disposal.DBA_CLAUSE, health_disposal.DBA_REASON)]


@pytest.mark.parametrize("text", [
    "确认后由应用方强杀会话 140226871195392",                               # 强杀不补
    "确认后断开会话 140226871195392 并删除复制槽 cdc_slot",                 # 连带删除:补了「人工执行」会盖住删除缺的那一项
    "由应用方断开会话 140226871195392",                                      # 缺前置条件
    "确认该事务可以回滚后，由运维结束会话 140226871195392（需人工执行）",     # 明写了别的执行人
])
def test_session_end_with_other_gaps_is_not_filled_in(text):
    ledger = _ledger(INS09)
    rows = _rows(ledger, "E14", "E15", "E27")
    assert health_disposal.with_dba(text, rows) == text
    judgment = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": "P1", "title": "存在超长事务中空闲会话", "impact": "x", "action": text,
         "evidence_ids": ["E14", "E15", "E27"]}]})
    assert [rule for _f, rule, _m in health_disposal.gate_errors(ledger, judgment)] == [health_disposal.RULE]


def test_actions_outside_health_issues_are_not_filled_in():
    """照旧拦:只补巡检异常的处置;自拟处置(actions)缺「由 DBA」照旧退回。"""
    ledger = _ledger(INS09)
    judgment = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [], "actions": [
        {"text": "确认后断开会话 140226871195392", "evidence_ids": ["E14"], "priority": "P1", "target": "会话"}]})
    assert [rule for _f, rule, _m in health_disposal.gate_errors(ledger, judgment)] == [health_disposal.RULE]


# ---------------------------------------------------------------- 6. 逐分句取舍

def test_only_the_clause_that_does_not_fit_is_dropped():
    """H-INS-09 BfqnhJe 第 2 次提交:[1] 只因「后续在应用侧确保异常路径及时回滚」整条不采用;[2][7] 因「结合 XACT_IDLE 处置」
    「并关注……」。去掉对不上的分句,合格部分照用,被去掉的分句列进素材的未采用原文;[4] 没点名所引发现,照旧退回。"""
    got = prepare_submission(_ledger(INS09), _raw(INS09, 2))
    bad = _fields(got)
    assert not {"health_issues[1].action", "health_issues[2].action", "health_issues[7].action"} & bad
    assert "health_issues[4].action" in bad
    action = got.judgment.health_issues[1].action
    assert "由 DBA 断开该会话（pid 140226871195392）" in action and "后续在应用侧" not in action
    dropped = [c.original for c in got.corrections
               if c.field == "health_issues[1].action" and c.reason == health_disposal.TRIMMED_REASON]
    assert dropped == ["后续在应用侧确保异常路径及时回滚"]


def test_a_risky_clause_that_does_not_fit_keeps_the_old_rule():
    """照旧拦:对不上的分句里有清理、删除这类动作时不做取舍(不把它悄悄删掉),整条照旧规则。"""
    ledger = _ledger(INS09)
    rows = _rows(ledger, "E15", "E27")
    text = "复查复制槽 cdc_slot 的保留量，直接清理归档目录（需人工执行）"
    assert health_disposal.trimmed(text, rows) == (text, ())
    assert not health_disposal.accepted(text, rows)


def test_nothing_fits_still_empties_and_rejects():
    ledger = _ledger(INS09)
    raw = {"status": "issues_found", "health_issues": [
        {"severity": "P2", "title": "表空间 pg_default 占用量较大（1498.1G）", "impact": "表空间 pg_default 占用 1498.1G",
         "action": "结合业务情况统筹安排，后续推进优化", "evidence_ids": ["E16"], "exemption_code": "STORAGE_LARGE"}],
        "kb_adoption": _raw(INS09, 3)["kb_adoption"]}
    assert health_disposal.trimmed(raw["health_issues"][0]["action"], _rows(ledger, "E16"))[0] == ""
    got = prepare_submission(ledger, raw)
    assert "gate3.health_action_unadopted" in {v.rule for v in got.result.violations}


# ---------------------------------------------------------------- 7. 连锁码

def _issue(action, severity="P1", ids=("E14",)):
    return {"severity": severity, "title": "存在超长事务中空闲会话（11561s）", "impact": "x", "action": action,
            "evidence_ids": list(ids)}


def test_emptied_issue_action_is_not_reported_again_as_action_form():
    """处置已被清空、gate3.empty_text 会报时,不再重复报 inspect.action_form。"""
    j = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [_issue("")]})
    assert inspect_gate.action_errors(j, _ledger(INS09)) == []


def test_vague_or_covered_issue_action_still_gets_action_form():
    """照旧拦:没清空、写得不具体的照报;清空了但有自拟处置引了同一实测(gate3.empty_text 不报)的也照报。"""
    ledger = _ledger(INS09)
    vague = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [_issue("复查一下")]})
    assert [r for _f, r, _m in inspect_gate.action_errors(vague, ledger)] == ["inspect.action_form"]
    covered = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [_issue("")], "actions": [
        {"text": "复查会话", "evidence_ids": ["E14"], "priority": "P3", "target": "会话"}]})
    assert [f for f, _r, _m in inspect_gate.action_errors(covered, ledger)] == ["health_issues[0].action"]


# ---------------------------------------------------------------- 8. 混淆对

def test_lwlock_finding_does_not_raise_the_lock_cpu_pair():
    """H-INS-09 BfqnhJe 第 1 次提交只因 [4]「LWLOCK_EVENT 等待占比偏高」被要求对「锁与 CPU」表态。"""
    j = StructuredJudgment.from_dict(_raw(INS09, 1))
    assert inspect_gate.confusion_errors(j, _ledger(INS09)) == []


@pytest.mark.parametrize("title", ["行锁等待偏高（12 个会话）", "CPU 使用率偏高", "LWLOCK_EVENT 等待占比偏高，CPU 使用率 85%",
                                   "轻量级锁等待之外还有表锁阻塞"])
def test_real_lock_or_cpu_mentions_still_need_a_statement(title):
    j = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": "P2", "title": title, "impact": "x", "action": "复查", "evidence_ids": ["E18"]}]})
    assert [m for _f, _r, m in inspect_gate.confusion_errors(j, _ledger(INS09)) if "「锁与 CPU」" in m]


SLOT_LAG = ("此刻（检查于 2030-01-02 08:00:00），Checkpoint / WAL / Archiving：dn2 的 备库 dn2 的复制槽落后 = 12.0G"
            "（发现 WAL_SLOT_LAG，阈值 >=8.0G）")


def _slot_ledger():
    from common.evidence.ledger import EvidenceItem
    items = [EvidenceItem.from_dict({"id": eid, "source": "record:gaussdb-health", "kind": "measured", "category": "WAL",
                                     "metric": metric, "value": "12.0G", "objects": ["dn2"], "summary": summary,
                                     "confirmed": True, "ts": "2030-01-02 08:00:00"})
             for eid, metric, summary in (("E1", "备库 dn2 的复制槽落后", SLOT_LAG),
                                          ("E2", "概况", "此刻，Checkpoint / WAL / Archiving 概况：备库 dn2 的复制槽落后 12.0G"))]
    return EvidenceLedger(ledger_id="L-s", instance_key="k", env_summary="示例实例｜主库", items=tuple(items),
                          query_text="例行日检", inspect={"session_id": "s"})


def _slot_judgment(title="备库 dn2 的复制槽落后：12.0G", eid="E1"):
    return StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": "P2", "title": title, "impact": "保留 12.0G", "action": "复查备库 dn2 的复制槽",
         "evidence_ids": [eid]}]})


def test_pair_raised_only_by_the_findings_own_wording_is_stated_by_the_program():
    """标题只是照抄了发现的指标名与读数(「备库 dn2 的复制槽落后：12.0G」)就触发「复制延迟的网络与回放」:
    表态由发现本身的含义写出(submit_block.PAIR_NOTES),不退回,写作投影补进 data_interpretation、记进修正说明。"""
    ledger, j = _slot_ledger(), _slot_judgment()
    note = submit_block.PAIR_NOTES["WAL_SLOT_LAG"].format(id="E1", obj="dn2")
    assert inspect_gate.auto_pair_notes(ledger, j) == {"复制延迟的网络与回放": note}
    assert inspect_gate.confusion_errors(j, ledger) == []
    selected, edits = corrections.normalize_material(j, ledger)
    assert note in selected.data_interpretation
    assert [(c.original, c.replacement) for c in edits if c.field == "data_interpretation"] == [("", note)]


@pytest.mark.parametrize("ledger, judgment", [
    (_slot_ledger, lambda: _slot_judgment("备库 dn2 的复制槽落后：12.0G，备库回放延迟升高")),   # 标题里另有自己的判断
    (_slot_ledger, lambda: _slot_judgment(eid="E2")),                                                # 所引的不是带模板的发现
    (lambda: _ledger(INS09), lambda: _slot_judgment("复制槽 cdc_slot 未活跃，复制延迟持续增大", "E15")),
])
def test_pair_from_the_models_own_wording_still_needs_a_statement(ledger, judgment):
    ledger, j = ledger(), judgment()
    assert inspect_gate.auto_pair_notes(ledger, j) == {}
    assert [m for _f, _r, m in inspect_gate.confusion_errors(j, ledger) if "复制延迟的网络与回放" in m]
