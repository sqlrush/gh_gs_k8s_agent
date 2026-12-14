"""高风险 P0 与深挖模式的确定性同行复核检查单(Peer Review)。

触发条件:
  1. StructuredJudgment 中存在 P0 动作且 risk.level == '高' 或 risk.peer_review_required is True;
  2. 或调用方显式指定 --peer-review(深挖复核)。

职责:
  生成聚焦反证、时序因果、数据可信度与本地知识库冲突的四维自检清单,
  在本类截止线(分析类 150s / 搜索类 45s)内要求模型独立核验一次后再带 --peer-reviewed 渲染终稿。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

from .ledger import EvidenceLedger
from .schema import StructuredJudgment


@dataclass(frozen=True)
class PeerReviewChecklist:
    triggered: bool
    reason: str = ""
    risk_targets: Tuple[str, ...] = ()
    questions: Tuple[str, ...] = ()

    def render_markdown(self) -> str:
        if not self.triggered:
            return ""
        lines = [
            "## 同行复核检查单（高风险 P0 / 深挖自检）",
            "- **触发原因**：%s" % self.reason,
        ]
        if self.risk_targets:
            lines.append("- **高风险处置项**：%s" % "；".join(self.risk_targets))
        lines.append("- **请逐项自检反证，确认无误后带 `--peer-reviewed` 重新提交 render**：")
        for idx, q in enumerate(self.questions, 1):
            lines.append("  %d. %s" % (idx, q))
        return "\n".join(lines).rstrip() + "\n"


def needs_peer_review(judgment: StructuredJudgment, *, force: bool = False) -> bool:
    """判断是否需要触发同行复核。"""
    if force:
        return True
    for act in judgment.actions:
        if act.priority == "P0" and act.risk is not None:
            if act.risk.level == "高" or act.risk.peer_review_required:
                return True
    return False


def build_critic_checklist(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    *,
    force: bool = False,
) -> PeerReviewChecklist:
    """生成高风险 P0 / 深挖的四项确定性反证检查单。"""
    targets: List[str] = []
    for act in judgment.actions:
        if act.priority == "P0" and act.risk is not None and (act.risk.level == "高" or act.risk.peer_review_required):
            targets.append("%s（%s）" % (act.target or act.text[:32], act.risk.rollback_cost or act.risk.lock_level or "高风险"))

    triggered = bool(targets) or force
    if not triggered:
        return PeerReviewChecklist(triggered=False)

    from .inspect_gate import checklist_extra
    inspect_reason, inspect_questions = checklist_extra(ledger)    # 巡检档(v1.7.0);诊断台账两者皆空
    reason = ("存在高风险 P0 处置动作，需执行反证复核" if targets
              else inspect_reason or "用户/深挖流程显式要求同行复核")
    roots = judgment.confirmed_root_causes()
    rc_title = "；".join(r.title for r in roots[:2]) if roots else "当前结论"

    questions: List[str] = [
        "【反例排查】除「%s」外，台账中是否存在另一项已实测确证、与问题直接相关的核心根因被遗漏？" % rc_title[:48],
        "【因果时序】根因起始时间（长事务启动/DDL/计划跳变）是否严格早于或等于症状拐点，而非症状引发的次生结果？",
        "【数据可信度】%s" % (
            "本次存在可信度提醒或单项降级（%s），该缺失是否可能推翻当前高风险 P0 处置？"
            % "；".join((ledger.reliability_warnings + ledger.skipped_items)[:2])
            if (ledger.reliability_warnings or ledger.skipped_items)
            else "本次统计周期与采样覆盖是否足以支撑高风险 P0 处置（无跨重启/统计过短干扰）？"
        ),
        "【知识库与回滚】所提 P0 处置是否与本地现行规范或历史先例禁忌冲突？回滚代价与业务确认步骤是否已写明？",
        *inspect_questions,
    ]
    return PeerReviewChecklist(
        triggered=True,
        reason=reason,
        risk_targets=tuple(targets),
        questions=tuple(questions),
    )
