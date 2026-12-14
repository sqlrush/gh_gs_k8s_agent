"""证据门 · 巡检 / 健康问题(issues_found)的处置写法(common/evidence/health_disposal.py,v1.7.0)。

钉住:
- 健康检查自己给出的处置原话(「由运维恢复备库」「查归档目标端……为什么跟不上」)能被采用,不再被摘成空;
- 点名所引发现里对象(槽名、备库名)的处置能被采用;
- 高风险动作(删除复制槽、清理归档文件)必须带人工确认的前置条件和需人工执行,缺了明确退回并说缺什么;
  「不要手工清理」这类禁止说明不算高风险动作;
- 巡检档的「动作 + 对象 + 命令」认所引发现里的对象名;混淆对的短英文词按整词认(transaction 不算 IO);
- 记录适配层给复制槽、同步备、归档发现带上具体对象(槽名、备库名、归档节点);发现依据里的处置原文完整进台账,
  不被 120 字截断截掉(健康检查给的处置要能被引用);
- 结束会话也是高风险动作:会话号要是所引实测里点名的会话,还要写「确认……后」与「由 DBA」;
- 巡检异常的处置不会被悄悄删成空串:采用不了就明确退回并说缺什么;
- 诊断结论(confirmed 等)不走这条路。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence.gate import validate  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402
from common.skillrecord.base import finding_item, now_scope  # noqa: E402

AT = "此刻（检查于 2030-01-02 08:00:00）"
SLOT = ("%s，Checkpoint / WAL / Archiving：实例 的 复制槽 demo_slot = 未活跃，落后 300.0G（发现 WAL_SLOT_INACTIVE，阈值 应为活跃；"
        "pg_replication_slots.active=false，本次采样时没有活跃的消费连接。restart_lsn=1/0(当前写入位置 2/0)。如果写入继续…）" % AT)
SYNC = ("%s，Replication / Standby：实例 的 同步提交无可用同步备 = synchronous_commit=on、standby_names=sb_demo，但当前 0 个 sync 备库"
        "（发现 SYNC_COMMIT_NO_STANDBY，阈值 至少 1 个；没有 sync_state=sync 的备库，写入全部挂住。处置：由运维恢复备库；恢…）" % AT)
ARCH = ("%s，Checkpoint / WAL / Archiving：实例 的 归档落后量 = 100.0G（发现 ARCHIVE_LAG，阈值 >10.0G；分片 s1(归档节点 dn_demo):"
        "归档位置 1/0,当前日志位置 2/0。处置[需人工执行]:查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上;归档追上之…）" % AT)


def _item(eid, summary, metric, objects=("实例",)):
    return EvidenceItem.from_dict({"id": eid, "source": "record:gaussdb-health", "kind": "measured",
                                   "category": "Checkpoint / WAL / Archiving", "metric": metric, "value": "x",
                                   "objects": list(objects), "summary": summary, "confirmed": True,
                                   "ts": "2030-01-02 08:00:00"})


IDLE = ("%s，Long & Idle Transactions：7654321 的 pid 7654321 idle in transaction = 11557s（发现 XACT_IDLE，阈值 >30m0s；"
        "pg_stat_activity pid=7654321，从进入空闲状态计时。具体冲突行与历史阻塞链须另有采样）" % AT)


def _ledger(inspect=False):
    items = (_item("E1", SLOT, "复制槽 demo_slot"), _item("E2", SYNC, "同步提交无可用同步备"), _item("E3", ARCH, "归档落后量"),
             _item("E4", IDLE, "pid 7654321 idle in transaction", objects=("7654321",)))
    mark = {"session_id": "s", "window": {"begin": "2030-01-02 07:00:00", "end": "2030-01-02 08:10:00"}} if inspect else {}
    return EvidenceLedger(ledger_id="L-h", instance_key="k", env_summary="示例实例｜主库", items=items,
                          query_text="例行日检", inspect=mark)


def _issue(action, eid="E1", title="复制槽 demo_slot = 未活跃", severity="P1"):
    return {"status": "issues_found", "health_issues": [
        {"severity": severity, "title": title, "impact": "未活跃，落后 300.0G", "action": action, "evidence_ids": [eid]}]}


def _actions(result):
    return [h.action for h in result.judgment.health_issues]


def test_drop_slot_with_confirmation_and_manual_marker_is_adopted():
    text = "确认同步工具已下线、不再需要复制槽 demo_slot 后，由 DBA 删除复制槽 demo_slot（需人工执行）"
    result = prepare_submission(_ledger(), _issue(text))
    assert result.result.ok, result.result.violations
    assert _actions(result) == [text]


def test_drop_slot_without_confirmation_is_rejected_with_the_missing_part():
    result = prepare_submission(_ledger(), _issue("由 DBA 删除复制槽 demo_slot"))
    assert not result.result.ok
    reasons = [v.message for v in result.result.violations if v.rule == "gate3.high_risk_disposal"]
    assert reasons and "「删除」是高风险动作" in reasons[0] and "前置条件" in reasons[0] and "需人工执行" not in reasons[0]
    both = prepare_submission(_ledger(), _issue("删除复制槽 demo_slot"))
    reason = [v.message for v in both.result.violations if v.rule == "gate3.high_risk_disposal"][0]
    assert "前置条件" in reason and "需人工执行" in reason


def test_health_check_disposal_text_is_adopted():
    result = prepare_submission(_ledger(), _issue("由运维恢复备库", eid="E2", title="同步提交无可用同步备", severity="P0"))
    assert result.result.ok, result.result.violations
    assert _actions(result) == ["由运维恢复备库"]
    named = prepare_submission(_ledger(), _issue("由运维恢复备库 sb_demo", eid="E2", title="同步提交无可用同步备"))
    assert named.result.ok and _actions(named) == ["由运维恢复备库 sb_demo"]


def test_prohibition_is_not_a_high_risk_action():
    text = "查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上，归档追上之前不要手工清理 xlog 目录"
    result = prepare_submission(_ledger(), _issue(text, eid="E3", title="归档落后量"))
    assert result.result.ok, result.result.violations
    assert _actions(result) == [text]
    bare = prepare_submission(_ledger(), _issue("由运维清理归档目标端的旧归档文件", eid="E3", title="归档落后量"))
    assert any(v.rule == "gate3.high_risk_disposal" for v in bare.result.violations)


def test_disposal_naming_an_object_outside_the_evidence_is_not_adopted():
    result = prepare_submission(_ledger(), _issue("由运维恢复备库 sb_other_node", eid="E3", title="归档落后量"))
    assert all(a != "由运维恢复备库 sb_other_node" for a in _actions(result))


def test_inspect_action_form_accepts_object_names_from_the_evidence():
    ledger = _ledger(inspect=True)
    ok = validate(ledger, StructuredJudgment.from_dict(_issue(
        "确认同步工具已下线、不再需要复制槽 demo_slot 后，由 DBA 删除复制槽 demo_slot（需人工执行）")))
    assert "inspect.action_form" not in {v.rule for v in ok.violations}
    vague = validate(ledger, StructuredJudgment.from_dict(_issue("由 DBA 处理一下")))
    assert "inspect.action_form" in {v.rule for v in vague.violations}


def test_confusion_pairs_match_short_english_words_as_words():
    from common.evidence import inspect_gate
    data = _issue("复查 demo_slot")
    data.update(status="confirmed", root_causes=[{"title": "长 transaction 挡住回收", "db_mechanism": "事务未提交"}])
    rules = [name for _, rule, msg in inspect_gate.confusion_errors(StructuredJudgment.from_dict(data))
             for name in [msg] if rule == "inspect.confusion_pair"]
    assert not any("IO 与计划" in m for m in rules)
    data["root_causes"][0]["title"] = "IO 打满导致变慢"
    assert any("IO 与计划" in m for _, _, m in inspect_gate.confusion_errors(StructuredJudgment.from_dict(data)))


def test_diagnosis_conclusions_do_not_take_the_health_path():
    data = {"status": "confirmed", "root_causes": [{"id": "RC1", "title": "复制槽 demo_slot 未活跃", "primary_object": "demo_slot",
                                                    "app_view": "空间增长", "db_mechanism": "复制槽保留 WAL", "evidence_ids": ["E1"],
                                                    "confirm_check": {k: ["E1"] for k in ("exists_ids", "time_match_ids",
                                                                                          "magnitude_ids", "chain_closed_ids")}}],
            "actions": [{"priority": "P1", "owner": "dba", "root_cause_id": "RC1", "kind": "未知", "target": "复制槽 demo_slot",
                         "text": "由 DBA 删除复制槽 demo_slot", "evidence_ids": ["E1"], "manual": True, "executor": "DBA",
                         "approval": "需要且待审批", "why": "保留 WAL", "verify": "复查空间", "risk_reason": "下游要重做全量"}]}
    rules = {v.rule for v in validate(_ledger(), StructuredJudgment.from_dict(data)).violations}
    assert "gate3.high_risk_disposal" not in rules


def test_record_names_the_slot_standby_and_archive_node():
    scope = now_scope("2030-01-02 08:00:00")
    slot = finding_item({"code": "WAL_SLOT_INACTIVE", "metric": "复制槽 demo_slot", "value": "未活跃", "dimension": "Logs",
                         "evidence": "pg_replication_slots.active=false"}, scope, "gaussdb-health")
    lag = finding_item({"code": "WAL_SLOT_LAG", "metric": "复制槽 demo_slot 落后", "value": "3.0G"}, scope, "gaussdb-health")
    sync = finding_item({"code": "SYNC_COMMIT_NO_STANDBY", "metric": "同步提交无可用同步备",
                         "value": "synchronous_commit=on、standby_names=ANY 1(sb_a,sb_b)，但当前 0 个 sync 备库"},
                        scope, "gaussdb-health")
    arch = finding_item({"code": "ARCHIVE_LAG", "metric": "归档落后量", "value": "100.0G",
                         "evidence": "分片 s1(归档节点 dn_demo):归档位置 1/0"}, scope, "gaussdb-health")
    unknown = finding_item({"code": "ARCHIVE_LAG", "metric": "归档落后量", "value": "100.0G",
                            "evidence": "分片 s1(归档节点 未知):归档位置 1/0"}, scope, "gaussdb-health")
    assert slot["objects"] == ["demo_slot"] and lag["objects"] == ["demo_slot"]
    assert sync["objects"] == ["sb_a", "sb_b"] and arch["objects"] == ["dn_demo"] and unknown["objects"] == ["实例"]


def test_record_keeps_the_whole_disposal_text_of_a_finding():
    from common.evidence import health_disposal
    long_head = "pg_replication_slots.active=false，本次采样时没有活跃的消费连接。" + "说明" * 60 + "。"
    disposal = ("处置[需人工执行]:先确认下游(备份软件 / 订阅方 / 备库)是否还需要这个槽,再由 DBA 处理;"
                "风险高 —— 槽删掉后下游要从头重做全量,删除不能是第一步")
    item = finding_item({"code": "WAL_SLOT_INACTIVE", "metric": "复制槽 demo_slot", "value": "未活跃", "threshold": "应为活跃",
                         "evidence": long_head + disposal}, now_scope("2030-01-02 08:00:00"), "gaussdb-health")
    assert disposal in item["summary"] and "…" in item["summary"].split("处置")[0]
    row = EvidenceItem.from_dict({**item, "id": "E1", "confirmed": True})
    steps = health_disposal.disposal_steps([row])
    assert any("再由 dba 处理" in s or "再由 DBA 处理" in s for s in steps), steps
    short = finding_item({"code": "XACT_IDLE", "metric": "pid 1 idle", "value": "10s", "evidence": "没有处置的依据"},
                         now_scope("2030-01-02 08:00:00"), "gaussdb-health")
    assert short["summary"].endswith("（发现 XACT_IDLE，阈值 ；没有处置的依据）")


KILL = "与 demo-svc 负责人确认该事务可以回滚后，由 DBA 结束会话 7654321（需人工执行）"


def test_end_session_with_confirmation_and_dba_is_adopted_not_emptied():
    result = prepare_submission(_ledger(), _issue(KILL, eid="E4", title="pid 7654321 idle", severity="P2"))
    assert result.result.ok, result.result.violations
    assert _actions(result) == [KILL]


def test_end_session_without_confirmation_or_dba_is_rejected():
    bare = prepare_submission(_ledger(), _issue("由 DBA 结束会话 7654321", eid="E4", title="pid 7654321 idle", severity="P2"))
    reasons = [v.message for v in bare.result.violations if v.rule == "gate3.high_risk_disposal"]
    assert not bare.result.ok and reasons and "前置条件" in reasons[0]
    ops = prepare_submission(_ledger(), _issue("确认该事务可以回滚后，由运维结束会话 7654321（需人工执行）", eid="E4",
                                               title="pid 7654321 idle", severity="P2"))
    reasons = [v.message for v in ops.result.violations if v.rule == "gate3.high_risk_disposal"]
    assert not ops.result.ok and reasons and "由 DBA" in reasons[0]


def test_health_action_that_cannot_be_adopted_is_rejected_not_emptied():
    for text in ("确认该事务可以回滚后，由 DBA 结束会话 1111111（需人工执行）", "由运维把数据库整体优化一遍"):
        result = prepare_submission(_ledger(), _issue(text, eid="E4", title="pid 7654321 idle", severity="P2"))
        if result.result.ok:
            assert all(_actions(result)), "处置被悄悄删成空串:%s" % text
        else:
            assert any(v.field == "health_issues[0].action" for v in result.result.violations), result.result.violations
    odd = prepare_submission(_ledger(), _issue("由运维把数据库整体优化一遍", eid="E4", title="pid 7654321 idle", severity="P2"))
    assert not odd.result.ok
    reason = [v.message for v in odd.result.violations if v.field == "health_issues[0].action"][0]
    assert "所引实测" in reason
