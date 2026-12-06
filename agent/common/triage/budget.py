"""诊断分档预算与 6 条停止规则确定性评估(对齐 RULINGS.md 第三节 60 秒纪律)。

三档模型步数与耗时预算:
  · FAST(快答):    ≤2 步 / ≤10s(基本信息、追问、复查、知识问答);
  · STANDARD(标准): ≤4 步 / 硬上限 60s(首诊 10s + 分支 25s + 合并渲染 15s + 10s 余量,45s 截止渲染);
  · DEEP(深挖):    须用户同意并预估耗时(时段对比、日志解析、全面复核)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

TIER_FAST = "fast"
TIER_STANDARD = "standard"
TIER_DEEP = "deep"

STOP_NONE = ""
STOP_EXPLAINED = "STOP_EXPLAINED"
STOP_DB_NORMAL = "STOP_DB_NORMAL"
STOP_EVIDENCE_INSUFFICIENT = "STOP_EVIDENCE_INSUFFICIENT"
STOP_BUDGET = "STOP_BUDGET"
STOP_TIME_BUDGET = "STOP_TIME_BUDGET"
STOP_HEALTH_NO_DRILLDOWN = "STOP_HEALTH_NO_DRILLDOWN"

EXPLAINED_SHARE_THRESHOLD = 70.0
RENDER_DEADLINE_S = 45.0
HARD_LIMIT_S = 60.0
TRIAGE_BUDGET_S = 10.0
BRANCH_BUDGET_S = 25.0
SINGLE_SQL_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class BudgetSpec:
    tier: str
    max_model_steps: int
    hard_limit_s: float
    render_deadline_s: float
    single_query_timeout_s: float = SINGLE_SQL_TIMEOUT_S

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "max_model_steps": self.max_model_steps,
            "hard_limit_s": self.hard_limit_s,
            "render_deadline_s": self.render_deadline_s,
            "single_query_timeout_s": self.single_query_timeout_s,
        }


BUDGETS: Dict[str, BudgetSpec] = {
    TIER_FAST: BudgetSpec(TIER_FAST, max_model_steps=2, hard_limit_s=10.0, render_deadline_s=8.0),
    TIER_STANDARD: BudgetSpec(TIER_STANDARD, max_model_steps=4, hard_limit_s=HARD_LIMIT_S, render_deadline_s=RENDER_DEADLINE_S),
    TIER_DEEP: BudgetSpec(TIER_DEEP, max_model_steps=6, hard_limit_s=120.0, render_deadline_s=95.0),
}


@dataclass(frozen=True)
class StopDecision:
    """停止规则评估结论。"""
    should_stop: bool
    code: str
    reason: str
    dominant_wait_only: str = ""
    elapsed_s: float = 0.0
    steps_used: int = 0
    budget: BudgetSpec = BUDGETS[TIER_STANDARD]
    triggered_rules: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "should_stop": self.should_stop,
            "code": self.code,
            "reason": self.reason,
            "dominant_wait_only": self.dominant_wait_only,
            "elapsed_s": round(self.elapsed_s, 2),
            "steps_used": self.steps_used,
            "budget": self.budget.to_dict(),
            "triggered_rules": list(self.triggered_rules),
        }


def spec_for_tier(tier: str) -> BudgetSpec:
    key = str(tier or "").strip().lower()
    if key == "quick":
        key = TIER_FAST
    return BUDGETS.get(key, BUDGETS[TIER_STANDARD])


def evaluate_stop_rules(
    *,
    tier: str = TIER_STANDARD,
    mode: str = "diagnose",
    top_cause_share_pct: float = 0.0,
    top_cause_confirmed: bool = False,
    share_measure: str = "异常增量占比",
    db_normal_signal: bool = False,
    historical_lock_confirmed: bool = False,
    evidence_gap: str = "",
    dominant_wait_class: str = "",
    steps_used: int = 1,
    elapsed_s: float = 0.0,
    skipped_items: Optional[List[str]] = None,
) -> StopDecision:
    """确定性评估 6 条停止规则,返回是否应当立即收敛渲染及原因码。"""
    spec = spec_for_tier(tier)
    triggered: List[str] = []

    if dominant_wait_class and dominant_wait_class != "OTHER":
        triggered.append("only_dominant_wait_class:%s" % dominant_wait_class)
    if skipped_items:
        triggered.append("single_sql_timeout_degraded:%d" % len(skipped_items))

    # 规则 5: 健康检查模式不下钻故障根因
    if str(mode or "").strip().lower() == "health":
        triggered.append(STOP_HEALTH_NO_DRILLDOWN)
        return StopDecision(
            should_stop=True, code=STOP_HEALTH_NO_DRILLDOWN,
            reason="健康检查模式只做三档分级，不下钻故障根因",
            dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
            steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
        )

    # 规则 3b: 时间预算截止线(45s 强制进入收敛渲染,守住 60s 硬线)
    if elapsed_s >= spec.render_deadline_s:
        triggered.append(STOP_TIME_BUDGET)
        return StopDecision(
            should_stop=True, code=STOP_TIME_BUDGET,
            reason="已耗时 %.1fs 达到 %.0fs 截止线，按已证实证据立即收敛渲染" % (elapsed_s, spec.render_deadline_s),
            dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
            steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
        )

    # 规则 1: 主因解释增量 >= 70% 且已证实
    if historical_lock_confirmed or (top_cause_confirmed and top_cause_share_pct >= EXPLAINED_SHARE_THRESHOLD):
        triggered.append(STOP_EXPLAINED)
        reason = ("所问时段的落表采样已还原持锁方与等待方" if historical_lock_confirmed else
                  "原因已确证，%s %.1f%%，停止扩展" % (share_measure, top_cause_share_pct))
        return StopDecision(
            should_stop=True, code=STOP_EXPLAINED,
            reason=reason,
            dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
            steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
        )

    if evidence_gap:
        triggered.append(STOP_EVIDENCE_INSUFFICIENT)
        return StopDecision(
            should_stop=True, code=STOP_EVIDENCE_INSUFFICIENT, reason=evidence_gap,
            dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
            steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
        )

    # 规则 2: 数据库侧时间模型相对基线无显著增长 / 命中低负载闸
    if db_normal_signal:
        triggered.append(STOP_DB_NORMAL)
        return StopDecision(
            should_stop=True, code=STOP_DB_NORMAL,
            reason="本次采样范围内没有观察到数据库侧瓶颈",
            dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
            steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
        )

    # 规则 3a: 模型步数预算用尽(留最后 1 步给渲染)
    if steps_used >= max(1, spec.max_model_steps - 1):
        triggered.append(STOP_BUDGET)
        return StopDecision(
            should_stop=True, code=STOP_BUDGET,
            reason="已用 %d 步逼近 %s 档上限(%d 步)，停止扩展直接收敛" % (steps_used, spec.tier, spec.max_model_steps),
            dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
            steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
        )

    return StopDecision(
        should_stop=False, code=STOP_NONE,
        reason="尚未完全收敛，可按调度计划继续定向确证",
        dominant_wait_only=dominant_wait_class, elapsed_s=elapsed_s,
        steps_used=steps_used, budget=spec, triggered_rules=tuple(triggered),
    )
