"""诊断分档预算与 6 条停止规则确定性评估(对齐 RULINGS.md 第三节响应纪律)。

v1.6.1(用户 12-07)起问题分两类,各有响应上限:
  · 分析类:结论要靠模型多轮推理(数据库变慢的核心根因、慢 SQL 优化方案等),180 秒内答完;
  · 搜索类:有标准答案可查(数据库版本、主备角色、规范怎么规定等),严格 60 秒内答完。

三档模型步数与耗时预算:
  · FAST(快答):    ≤2 步 / ≤10s(基本信息、追问、复查、知识问答);
  · STANDARD(标准): ≤4 步 / 硬上限 180s(首诊 10s + 分支 60s + 合并渲染与写作,150s 截止渲染,留 30s 写作);
                    搜索类问题走首诊时截止线仍是 45s、硬线 60s;
                    分析类复合题(首轮发现 ≥2 条独立线索,判据见 compound.py)自动延长到 300s、260s 截止,不问用户;
  · DEEP(深挖):    须用户同意并预估耗时(时段对比、日志解析、全面复核)。

v1.7.0 另有巡检类(inspect_limit_s / inspect_render_deadline_s):默认 300 秒、最长 600 秒,取证截止线为时限的 85%。
"""
from __future__ import annotations

import math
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
# 停止评估是 CONTINUE、原因里写着必须先做的下一步(登录备库再首诊等)时记进 triggered_rules(v1.6.2):
# 首诊摘要据此把模板标题换成「先按上方下一步执行」,不再写「照抄即提交」(summary._wait_title)
RULE_NEXT_STEP_FIRST = "next_step_first"

EXPLAINED_SHARE_THRESHOLD = 70.0

QUESTION_ANALYSIS = "analysis"
QUESTION_SEARCH = "search"
# 两类问题的响应上限与渲染截止线(截止线到了就按已证实证据收敛,余下时间留给写作)
ANALYSIS_LIMIT_S = 180.0
ANALYSIS_RENDER_DEADLINE_S = 150.0
SEARCH_LIMIT_S = 60.0
SEARCH_RENDER_DEADLINE_S = 45.0
RESPONSE_LIMITS_S = {QUESTION_ANALYSIS: ANALYSIS_LIMIT_S, QUESTION_SEARCH: SEARCH_LIMIT_S}
RENDER_DEADLINES_S = {QUESTION_ANALYSIS: ANALYSIS_RENDER_DEADLINE_S, QUESTION_SEARCH: SEARCH_RENDER_DEADLINE_S}
# 分析类复合题(v1.6.1):首轮发现不少于 COMPOUND_MIN_LEADS 条独立线索时自动延长,不再问用户;
# 与深挖档同样是 300s / 260s,但步数预算不变,也不需要用户同意。只作用于分析类,搜索类不延长。
COMPOUND_LIMIT_S = 300.0
COMPOUND_RENDER_DEADLINE_S = 260.0
COMPOUND_MIN_LEADS = 2

# 巡检类(v1.7.0 巡检镜像,设计 §7):时限由触发方的 deadline_s 给,默认 300 秒、最长 600 秒,按会话创建时刻计时;
# 取证截止线是时限的 85%,余下留给证据门与写作。只给巡检台账用,上面两类的口径不受影响。
QUESTION_INSPECT = "inspect"
INSPECT_DEFAULT_LIMIT_S = 300.0
INSPECT_MAX_LIMIT_S = 600.0
INSPECT_MIN_LIMIT_S = 60.0          # 太短的时限首轮定向都跑不完,按 60 秒托底
INSPECT_EVIDENCE_SHARE = 0.85


def inspect_limit_s(deadline_s: Any = None) -> float:
    """巡检的总时限:没给或给错按默认 300 秒,超过 600 秒按 600 秒,不足 60 秒按 60 秒。"""
    try:
        value = float(deadline_s)
    except (TypeError, ValueError, OverflowError):
        return INSPECT_DEFAULT_LIMIT_S
    if math.isnan(value) or value <= 0:
        return INSPECT_DEFAULT_LIMIT_S
    return max(INSPECT_MIN_LIMIT_S, min(INSPECT_MAX_LIMIT_S, value))


def inspect_render_deadline_s(deadline_s: Any = None) -> float:
    """巡检的取证截止线(时限的 85%):到了就停止取证,按已证实证据提交、收尾。"""
    return round(inspect_limit_s(deadline_s) * INSPECT_EVIDENCE_SHARE, 1)


# 标准诊断(分析类)的预算
RENDER_DEADLINE_S = ANALYSIS_RENDER_DEADLINE_S
HARD_LIMIT_S = ANALYSIS_LIMIT_S
TRIAGE_BUDGET_S = 10.0
BRANCH_BUDGET_S = 60.0
SINGLE_SQL_TIMEOUT_S = 10.0
# 首诊内置必查(v1.7.7,must_check_run.py):同一条 triage 里按问题类型当场跑的只读检查。全部最多 35 秒、单项最多
# 25 秒;离渲染截止线或本轮收尾时刻不到 60 秒(给模型一步提交加写作)就不跑,单项剩不到 8 秒也不跑。不改 180/150 的上限
MUST_CHECK_BUDGET_S = 35.0
MUST_CHECK_STEP_S = 25.0
MUST_CHECK_RESERVE_S = 60.0
MUST_CHECK_MIN_STEP_S = 8.0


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
    TIER_DEEP: BudgetSpec(TIER_DEEP, max_model_steps=6, hard_limit_s=300.0, render_deadline_s=260.0),
}


def _is_compound(question_class: str, compound: bool) -> bool:
    """复合题延长只给分析类(不认识的类别按分析类),搜索类始终 60s。"""
    return bool(compound) and str(question_class or "").strip().lower() != QUESTION_SEARCH


def render_deadline_for(question_class: str, *, compound: bool = False) -> float:
    """按问题类别取渲染截止线;不认识的类别按分析类。compound=True 时分析类复合题取 260s,搜索类不受影响。"""
    if _is_compound(question_class, compound):
        return COMPOUND_RENDER_DEADLINE_S
    return RENDER_DEADLINES_S.get(str(question_class or "").strip().lower(), ANALYSIS_RENDER_DEADLINE_S)


def response_limit_for(question_class: str, *, compound: bool = False) -> float:
    """按问题类别取响应上限;不认识的类别按分析类。compound=True 时分析类复合题取 300s。"""
    if _is_compound(question_class, compound):
        return COMPOUND_LIMIT_S
    return RESPONSE_LIMITS_S.get(str(question_class or "").strip().lower(), ANALYSIS_LIMIT_S)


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

    # 规则 3b: 时间预算截止线(分析类 150s / 搜索类 45s 强制进入收敛渲染,守住 180s / 60s 硬线)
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
