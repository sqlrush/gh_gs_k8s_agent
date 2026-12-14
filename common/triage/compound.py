"""分析类复合题自动延长(v1.6.1):首轮发现不止一条独立线索时,本轮时限 180 → 300 秒,不再问用户。

判据复用首诊已有的两路信号,不另起一套:
  · 候选根因(candidates.candidate_causes,首诊与证据门共用):每个候选是一条独立的根因线索,
    两个及以上即「多根因」;
  · 调度分支(dispatch.infer_candidate_branches):查证锁阻塞(B_LOCK)、SQL(B_SQL / B_WDR_SQL)、
    内存(B_MEM)的分支各是一个异常方向;同一方向已有候选根因时不重复计数。
    变更追溯(B_CHANGE)、知识库复核(B_KB / B_KB_NORM)、WDR 负载画像(B_WDR_LOAD)是为已有异常做互证,
    巡检分支(B_HEALTH_*)只在健康检查里出现,都不单独算方向。
只在标准档分析类、首诊尚未收敛(停止规则未命中)时生效;搜索类、快答档、深挖档(仍须用户同意)保持不变。
巡检(v1.7.0,有现象画像)一律按分析类判:没有原话时不能靠原话分类,而巡检本身就是分析。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import budget
from .candidates import question_class
from .dispatch import DispatchPlan
from .history import SOURCE as HISTORICAL_LOCK
from .cpu_rank import SESSION_SOURCE as CPU_SESSIONS
from .running_mem import SOURCE as RUNNING_MEM
from .running_sql import SOURCE as RUNNING_SQL

LEAD_LOCK = "锁阻塞"
LEAD_SQL = "SQL"
LEAD_MEMORY = "内存"

_BRANCH_LEADS = {"B_LOCK": LEAD_LOCK, "B_SQL": LEAD_SQL, "B_WDR_SQL": LEAD_SQL, "B_MEM": LEAD_MEMORY}
_SOURCE_LEADS = {
    "triage.lock_chain": LEAD_LOCK, HISTORICAL_LOCK: LEAD_LOCK,
    "sqltune.plan": LEAD_SQL, "triage.sql_delta": LEAD_SQL, RUNNING_SQL: LEAD_SQL, CPU_SESSIONS: LEAD_SQL,
    RUNNING_MEM: LEAD_MEMORY,
}


@dataclass(frozen=True)
class CompoundAssessment:
    """首轮线索评估:leads 为发现的独立线索(按发现顺序),extended 表示本轮已自动延长。"""
    leads: Tuple[str, ...] = ()
    extended: bool = False

    @property
    def limit_s(self) -> float:
        return budget.COMPOUND_LIMIT_S if self.extended else budget.ANALYSIS_LIMIT_S

    @property
    def render_deadline_s(self) -> float:
        return budget.COMPOUND_RENDER_DEADLINE_S if self.extended else budget.ANALYSIS_RENDER_DEADLINE_S

    def notice(self) -> str:
        """首诊回执里的一行说明,告诉模型新的截止线;未延长时为空。"""
        if not self.extended:
            return ""
        # 方向之间用「；」:候选标题里本身可能有「、」「，」,用「、」拼读起来像多出几个方向
        return "时限：发现 %d 个独立方向（%s），本轮时限自动延长到 %.0f 秒，%.0f 秒截止取证，不必征求用户同意。" % (
            len(self.leads), "；".join(self.leads), self.limit_s, self.render_deadline_s)

    def to_dict(self) -> Dict[str, Any]:
        return {"leads": list(self.leads), "extended": self.extended,
                "limit_s": self.limit_s, "render_deadline_s": self.render_deadline_s}


def _lead_label(kind: str, obj: str) -> str:
    """方向 + 对象;对象自己已带方向前缀(如 SQL 方向的对象写成「SQL <语句号>」)时不重复。"""
    if not obj:
        return kind
    return obj if obj == kind or obj.startswith(kind + " ") else "%s %s" % (kind, obj)


def _candidate_leads(candidates: Sequence[Mapping[str, Any]], sources: Mapping[str, str]) -> List[Tuple[str, str]]:
    """每个候选根因一条线索:(方向, 带对象的标签)。来源未登记的候选按自身标题算一个方向。"""
    leads = []
    for cand in candidates:
        cid = str(cand.get("candidate_id") or "")
        kind = _SOURCE_LEADS.get(sources.get(cid, ""), str(cand.get("title") or cid))
        leads.append((kind, _lead_label(kind, str(cand.get("primary_object") or "").strip())))
    return leads


def _branch_leads(plan: Optional[DispatchPlan], covered: Iterable[str]) -> List[str]:
    """调度分支里的异常方向,去掉已有候选根因覆盖的方向和互证类分支。"""
    seen = set(covered)
    leads = []
    for branch in (plan.branches if plan is not None else ()):
        kind = _BRANCH_LEADS.get(branch.id)
        if kind and kind not in seen:
            seen.add(kind)
            leads.append(kind)
    return leads


def assess_compound(*, query_text: str, candidates: Sequence[Mapping[str, Any]], evidence: Sequence[Any],
                    plan: Optional[DispatchPlan], stop: budget.StopDecision,
                    inspection: bool = False) -> CompoundAssessment:
    """确定性判断首轮是否发现不止一条独立线索,并决定本轮是否自动延长到复合档。"""
    sources = {str(getattr(ev, "id", "")): str(getattr(ev, "source", "")) for ev in evidence}
    by_candidate = _candidate_leads(candidates, sources)
    leads = tuple(label for _kind, label in by_candidate) + tuple(
        _branch_leads(plan, (kind for kind, _label in by_candidate)))
    analysis = inspection or question_class(query_text) == budget.QUESTION_ANALYSIS
    eligible = (analysis and not stop.should_stop
                and stop.budget.tier == budget.TIER_STANDARD)
    return CompoundAssessment(leads=leads, extended=eligible and len(leads) >= budget.COMPOUND_MIN_LEADS)


def extend_plan(plan: Optional[DispatchPlan], assessment: CompoundAssessment) -> Optional[DispatchPlan]:
    """延长后调度计划的截止线与硬线同步改为复合档,分支 --branch-deadline 也按新截止线封顶。"""
    if plan is None or not assessment.extended:
        return plan
    return replace(plan, render_deadline_s=assessment.render_deadline_s, hard_limit_s=assessment.limit_s)
