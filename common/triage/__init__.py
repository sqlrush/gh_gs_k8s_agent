"""首诊包共用模块:时间模型、SQL 变化拆解、停止规则预算、并行调度计划、变更追溯与精简摘要。"""
from .budget import (
    BUDGETS,
    BudgetSpec,
    STOP_BUDGET,
    STOP_DB_NORMAL,
    STOP_EVIDENCE_INSUFFICIENT,
    STOP_EXPLAINED,
    STOP_HEALTH_NO_DRILLDOWN,
    STOP_NONE,
    STOP_TIME_BUDGET,
    StopDecision,
    TIER_DEEP,
    TIER_FAST,
    TIER_STANDARD,
    evaluate_stop_rules,
    spec_for_tier,
)
from .changes import ChangesReport, collect_changes, render_changes_markdown
from .dispatch import (
    DEFAULT_FANOUT_MAX,
    ENV_FANOUT_MAX,
    FANOUT_SERIAL_THRESHOLD_S,
    DispatchBranch,
    DispatchPlan,
    build_dispatch_plan,
    fanout_max,
    infer_candidate_branches,
)
from .pack import (
    DEFAULT_CONCURRENCY,
    ENV_TRIAGE_CONCURRENCY,
    LockChainSummary,
    TriageEvidence,
    TriagePack,
    analyze_lock_chain,
    collect_triage,
    triage_concurrency,
)
from .sql_delta import SqlDeltaItem, analyze_sql_deltas, classify_sql_driver, is_maintenance_sql
from .summary import MAX_SUMMARY_BYTES, render_triage_summary
from .time_model import TimeModelSummary, analyze_time_model, derive_realtime_time_model, detect_onset_shape

__all__ = [
    "BUDGETS", "BudgetSpec", "StopDecision", "STOP_NONE", "STOP_EXPLAINED", "STOP_DB_NORMAL",
    "STOP_BUDGET", "STOP_TIME_BUDGET", "STOP_HEALTH_NO_DRILLDOWN", "STOP_EVIDENCE_INSUFFICIENT",
    "TIER_FAST", "TIER_STANDARD", "TIER_DEEP", "evaluate_stop_rules", "spec_for_tier",
    "ChangesReport", "collect_changes", "render_changes_markdown",
    "DEFAULT_FANOUT_MAX", "ENV_FANOUT_MAX", "FANOUT_SERIAL_THRESHOLD_S",
    "DispatchBranch", "DispatchPlan", "build_dispatch_plan", "fanout_max", "infer_candidate_branches",
    "DEFAULT_CONCURRENCY", "ENV_TRIAGE_CONCURRENCY", "LockChainSummary", "TriageEvidence", "TriagePack",
    "analyze_lock_chain", "collect_triage", "triage_concurrency",
    "SqlDeltaItem", "analyze_sql_deltas", "classify_sql_driver", "is_maintenance_sql",
    "MAX_SUMMARY_BYTES", "render_triage_summary",
    "TimeModelSummary", "analyze_time_model", "derive_realtime_time_model", "detect_onset_shape",
]
