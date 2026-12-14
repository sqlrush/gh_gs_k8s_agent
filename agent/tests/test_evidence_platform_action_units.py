"""证据门 · 对根因对象的人工平台操作(common/evidence/platform_action.py,v1.7.0)。

钉住:根因是平台上的配置(如自动备份策略被改到业务时段)时,「在管控平台把备份窗口改回夜间」「开启备份流控」这类处置:
- 点名根因对象、写明需人工在管控平台操作(或按变更流程)、写明改成什么 / 开什么,就照写采用;
- 缺哪样就明确退回(gate3.platform_action)并说缺什么,不再整条悄悄丢掉、素材只剩「没有能落地的处置建议」;
- 调参数、结束会话这类处置不走这条路(各有自己的规则);不提平台的处置照旧。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import renderer  # noqa: E402
from common.evidence.gate import validate  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402

RULE = "gate3.platform_action"
WINDOW = {"begin": "2030-01-03 09:00:00", "end": "2030-01-03 10:00:00", "mode": "window"}


def _api(eid, source, metric, summary, ts="", objects=()):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": "inspect", "metric": metric,
                                   "value": {"api": source[4:], "count": 1, "rows": []}, "objects": list(objects),
                                   "summary": summary, "confirmed": True, "ts": ts})


def _ledger():
    items = (
        _api("E1", "api:inspect.external_load", "cause",
             "主机 CPU 自 09:30 起突增，比库内口径高出约 60 个百分点：平台曲线由约 35.0% 升到 95.0%（2030-01-03 09:50:00），"
             "与自动备份（backup_id bk-demo，2030-01-03 09:30:05 开始）同时开始；按自动备份策略，全量备份窗口为 09:30-10:30",
             "2030-01-03 09:50:00", ("bk-demo", "自动备份")),
        _api("E2", "api:api.gaussdb.backup.policy", "change", "自动备份策略：全量备份窗口 09:30-10:30，周期 1,2,3,4,5,6,7，不限速"),
        _api("E3", "api:api.tpops.audit.operations", "change",
             "时间窗内平台上对本实例的操作 1 条：2030-01-01 16:19:11 ops_demo「setBackupPolicy」normal", "2030-01-01 16:19:11"),
        _api("E4", "api:api.gaussdb.backup.list", "change",
             "时间窗内本实例的备份 2 次：auto BUILDING（2030-01-03 09:30:05 ~ 未结束）；auto COMPLETED（2030-01-01 01:30:09 ~ "
             "2030-01-01 02:01:04，用时 31 分钟，success）", "2030-01-03 09:30:05"),
    )
    return EvidenceLedger(ledger_id="L-p", instance_key="k", env_summary="示例实例｜主库", items=items,
                          query_text="主机 CPU 告警和库内口径对不上", eval_window=dict(WINDOW))


def _judgment(*texts, **over):
    root = {"id": "RC1", "title": "自动备份策略被改到业务时段", "primary_object": "自动备份策略",
            "app_view": "业务时段主机变慢", "db_mechanism": "备份进程占主机 CPU", "evidence_ids": ["E1", "E2", "E3"],
            "confirm_check": {"exists_ids": ["E1"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"],
                              "chain_closed_ids": ["E1"]}}
    actions = [{"priority": "P2", "owner": "ops", "root_cause_id": "RC1", "target": "自动备份策略", "text": text,
                "why": "备份进程占主机 CPU", "verify": "复查主机 CPU 曲线", "risk_reason": "只改备份的执行时段",
                "evidence_ids": ["E1", "E2", "E3"], "manual": True, "kind": "未知", "executor": "未知",
                "approval": "需要且待审批", **over} for text in texts]
    return {"status": "confirmed", "root_causes": [root], "actions": actions}


BACK = "在管控平台把 `自动备份策略` 的备份窗口从 09:30-10:30 改回 01:30-02:30（需人工在平台上操作）"
THROTTLE = "在管控平台为 `自动备份策略` 开启备份流控（需人工在平台上操作）"
BOTH = ("由平台管理员向 ops_demo 核实改动原因后,在管控平台把 `自动备份策略` 的开始时间从 09:30-10:30 改回 01:30-02:30,"
        "或开启备份流控(限速)（需人工在管控平台操作）")


def _kept(result):
    return [a.text for a in result.judgment.actions]


def test_platform_operations_on_the_root_object_are_adopted():
    for text in (BACK, THROTTLE, BOTH, "按变更流程由运维在管控平台把 `自动备份策略` 的备份窗口改回夜间（需人工操作）"):
        result = prepare_submission(_ledger(), _judgment(text))
        assert result.result.ok, (text, result.result.violations)
        assert _kept(result) == [text], text


def test_material_lists_the_operation_instead_of_no_feasible_action():
    result = prepare_submission(_ledger(), _judgment(BOTH))
    text = renderer.render_writing_brief(_ledger(), result)
    assert "没有能落地的处置建议" not in text and "开启备份流控" in text


def test_missing_root_object_is_rejected_with_the_reason():
    result = prepare_submission(_ledger(), _judgment("在管控平台开启备份流控（需人工在平台上操作）", target="备份"))
    reasons = [v.message for v in result.result.violations if v.rule == RULE]
    assert not result.result.ok and reasons and "自动备份策略" in reasons[0]


def test_missing_manual_platform_wording_is_rejected():
    result = prepare_submission(_ledger(), _judgment("在管控平台把 `自动备份策略` 的备份窗口改回 01:30-02:30"))
    reasons = [v.message for v in result.result.violations if v.rule == RULE]
    assert not result.result.ok and reasons and "需人工在管控平台操作" in reasons[0]
    flag = prepare_submission(_ledger(), _judgment(BACK, manual=False))
    assert any(v.rule == RULE and "manual" in v.message for v in flag.result.violations)


def test_missing_operation_content_is_rejected():
    for text, word in (("在管控平台把 `自动备份策略` 改回（需人工在平台上操作）", "改回"),
                       ("在管控平台为 `自动备份策略` 开启（需人工在平台上操作）", "开启")):
        result = prepare_submission(_ledger(), _judgment(text))
        reasons = [v.message for v in result.result.violations if v.rule == RULE]
        assert not result.result.ok and reasons and "「%s」" % word in reasons[0], (text, result.result.violations)


def test_other_kinds_and_non_platform_actions_keep_their_rules():
    rules = {v.rule for v in validate(_ledger(), StructuredJudgment.from_dict(_judgment(
        "由运维评估后再处理备份"))).violations}
    assert RULE not in rules
    param = _judgment("在管控平台把 work_mem 改回 64MB（需人工在平台上操作）", kind="调参数", target="work_mem")
    assert RULE not in {v.rule for v in validate(_ledger(), StructuredJudgment.from_dict(param)).violations}
