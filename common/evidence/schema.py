"""结构化判断(StructuredJudgment)数据模型 —— 模型提交给证据门的唯一契约。

全部使用不可变 frozen dataclass,支持 JSON dict 往返序列化。
六种合法状态:
  - confirmed: 已确证核心根因(1 个或多个,按影响排序,每个均须过确证四条件)
  - potential: 潜在根因(v1.6.1):白名单证据不足以精准定位时,按可能性排序给 1–3 个潜在根因,
    每个都引本次实测证据并写明还差什么才能确证;可以挂 P0/P1 处置
  - inconclusive: 证据不足,还不能确定根因(D3 固定 3 项 + 1 个下一步;连潜在根因的实测支撑都没有时用)
  - db_normal: 数据库侧指标正常,指向应用/网络/上游排查
  - healthy: 巡检正常
  - issues_found: 巡检发现异常(健康检查版式)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from . import relayed_facts

VALID_STATUSES = ("confirmed", "potential", "inconclusive", "db_normal", "healthy", "issues_found")
# 带根因的结论:已确证根因与潜在根因共用 root_causes 字段、处置挂钩与写作素材
ROOTED_STATUSES = ("confirmed", "potential")
# 潜在根因最多 3 个(v1.6.1 用户 12-07:GRMP 与技能白名单不足以精准定位时放行,但不超过 3 个)
MAX_POTENTIAL_CAUSES = 3
VALID_PRIORITIES = ("P0", "P1", "P2", "INFO")
VALID_OWNERS = ("app", "ops", "dba", "both")
UNKNOWN_ACTION_FIELD = "未知"
ACTION_KINDS = ("应用侧处理", "结束会话", "收集统计信息", "建索引", "改语句", "调参数", "加监控",
                "复查观察", "合并小事务", "清理死元组", UNKNOWN_ACTION_FIELD)
ACTION_EXECUTORS = ("应用侧", "DBA", UNKNOWN_ACTION_FIELD)
ACTION_APPROVALS = ("不需要", "需要且已取得", "需要且待审批", "已被驳回", UNKNOWN_ACTION_FIELD)


def _str_tuple(raw: Any) -> Tuple[str, ...]:
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    values = raw if isinstance(raw, (list, tuple)) else (raw,) if raw is not None else ()
    return tuple(str(x).strip() for x in values if str(x).strip())


def _opt_float(raw: Any) -> Optional[float]:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ConfirmCheck:
    """确证四条件:存在性 / 时间吻合 / 量级贡献 / 因果闭环。"""
    exists_ids: Tuple[str, ...] = ()
    time_match_ids: Tuple[str, ...] = ()
    magnitude_ids: Tuple[str, ...] = ()
    chain_closed_ids: Tuple[str, ...] = ()

    def all_ids(self) -> Tuple[str, ...]:
        return self.exists_ids + self.time_match_ids + self.magnitude_ids + self.chain_closed_ids

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exists_ids": list(self.exists_ids),
            "time_match_ids": list(self.time_match_ids),
            "magnitude_ids": list(self.magnitude_ids),
            "chain_closed_ids": list(self.chain_closed_ids),
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "ConfirmCheck":
        d = data if isinstance(data, Mapping) else {}
        return cls(
            exists_ids=_str_tuple(d.get("exists_ids")),
            time_match_ids=_str_tuple(d.get("time_match_ids")),
            magnitude_ids=_str_tuple(d.get("magnitude_ids")),
            chain_closed_ids=_str_tuple(d.get("chain_closed_ids")),
        )


@dataclass(frozen=True)
class RootCause:
    """根因。status=='confirmed' 时为已确证核心根因(1 个或多个,按影响大小排序);
    status=='potential' 时为潜在根因(1–3 个,按可能性排序),missing 写明还差什么证据才能确证。"""
    title: str
    app_view: str
    db_mechanism: str
    primary_object: str = ""
    evidence_ids: Tuple[str, ...] = ()
    confirm_check: ConfirmCheck = field(default_factory=ConfirmCheck)
    id: str = ""
    impact: str = ""
    mechanism: str = ""
    evidence_points: Tuple[str, ...] = ()
    candidate_id: str = ""
    missing: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "title": self.title,
            "app_view": self.app_view,
            "db_mechanism": self.db_mechanism,
            "primary_object": self.primary_object,
            "evidence_ids": list(self.evidence_ids),
            "confirm_check": self.confirm_check.to_dict(),
        }
        if self.id:
            out["id"] = self.id
        if self.impact:
            out["impact"] = self.impact
        if self.mechanism:
            out["mechanism"] = self.mechanism
        if self.evidence_points:
            out["evidence_points"] = list(self.evidence_points)
        if self.candidate_id:
            out["candidate_id"] = self.candidate_id
        if self.missing:
            out["missing"] = self.missing
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RootCause":
        return cls(
            title=str(data.get("title") or "").strip(),
            app_view=str(data.get("app_view") or "").strip(),
            db_mechanism=str(data.get("db_mechanism") or "").strip(),
            primary_object=str(data.get("primary_object") or "").strip(),
            evidence_ids=_str_tuple(data.get("evidence_ids")),
            confirm_check=ConfirmCheck.from_dict(
                data.get("confirm_check") if isinstance(data.get("confirm_check"), Mapping) else None
            ),
            id=str(data.get("id") or "").strip(),
            impact=str(data.get("impact") or "").strip(),
            mechanism=str(data.get("mechanism") or "").strip(),
            evidence_points=_str_tuple(data.get("evidence_points")),
            candidate_id=str(data.get("candidate_id") or "").strip(),
            missing=str(data.get("missing") or "").strip(),
        )


@dataclass(frozen=True)
class SecondaryCause:
    """旧版附加根因入口，独立成因与主列表使用相同的确证条件。"""
    title: str
    contribution_pct: Optional[float] = None
    evidence_ids: Tuple[str, ...] = ()
    primary_object: str = ""
    app_view: str = ""
    db_mechanism: str = ""
    confirm_check: ConfirmCheck = field(default_factory=ConfirmCheck)
    id: str = ""

    def as_root(self, default_id: str) -> RootCause:
        return RootCause(self.title, self.app_view, self.db_mechanism, self.primary_object,
                         self.evidence_ids, self.confirm_check, self.id or default_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            **self.as_root(self.id).to_dict(),
            "contribution_pct": self.contribution_pct,
            "evidence_ids": list(self.evidence_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SecondaryCause":
        return cls(
            title=str(data.get("title") or "").strip(),
            id=str(data.get("id") or "").strip(),
            primary_object=str(data.get("primary_object") or "").strip(),
            app_view=str(data.get("app_view") or "").strip(),
            db_mechanism=str(data.get("db_mechanism") or "").strip(),
            confirm_check=ConfirmCheck.from_dict(data.get("confirm_check")),
            contribution_pct=_opt_float(data.get("contribution_pct")),
            evidence_ids=_str_tuple(data.get("evidence_ids")),
        )


@dataclass(frozen=True)
class InconclusiveInfo:
    """证据不足固定三项(D3:不退化成候选列表)。"""
    confirmed_so_far: str
    missing_evidence: str
    next_step: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "confirmed_so_far": self.confirmed_so_far,
            "missing_evidence": self.missing_evidence,
            "next_step": self.next_step,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InconclusiveInfo":
        return cls(
            confirmed_so_far=str(data.get("confirmed_so_far") or "").strip(),
            missing_evidence=str(data.get("missing_evidence") or "").strip(),
            next_step=str(data.get("next_step") or "").strip(),
        )


@dataclass(frozen=True)
class DbNormalInfo:
    """数据库侧正常时的精简说明(3–5 行)。"""
    summary: str
    key_metrics: Tuple[str, ...] = ()
    handoff_direction: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "summary": self.summary,
            "key_metrics": list(self.key_metrics),
            "handoff_direction": self.handoff_direction,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DbNormalInfo":
        return cls(
            summary=str(data.get("summary") or "").strip(),
            key_metrics=_str_tuple(data.get("key_metrics")),
            handoff_direction=str(data.get("handoff_direction") or "").strip(),
        )


@dataclass(frozen=True)
class KbAdoption:
    """本地知识库采用、未采用说明与缺陷裁定。"""
    precedent_matched: bool = False
    precedent_id: str = ""
    precedent_note: str = ""
    adopted_rule_ids: Tuple[str, ...] = ()
    not_adopted_reason: str = ""
    defect_verdict: str = ""
    rejected_precedent_evidence_ids: Tuple[str, ...] = ()
    adopted_precedent_ids: Tuple[str, ...] = ()
    # 已知缺陷归因的鉴别读数(v1.7.3):鉴别条件条号 → 本次实测编号,如 (("1", ("E3",)), ("2", ("E5", "E6")))
    defect_evidence: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    # 修正机会用完仍没说清区别的高分先例(v1.7.3 rc5):只由收口程序设置(submission.precedent_waiver),
    # 不从提交的 JSON 读、也不写回 JSON —— 模型不能自己声明「关系尚未核清」来绕过先例核对
    unresolved_precedent_ids: Tuple[str, ...] = ()

    def defect_evidence_map(self) -> Dict[str, Tuple[str, ...]]:
        return {k: ids for k, ids in self.defect_evidence}

    def matched_ids(self) -> Tuple[str, ...]:
        if not self.precedent_matched:
            return ()
        return tuple(dict.fromkeys(filter(None, (self.precedent_id, *self.adopted_precedent_ids))))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "precedent_matched": self.precedent_matched,
            "precedent_id": self.precedent_id,
            "precedent_note": self.precedent_note,
            "adopted_rule_ids": list(self.adopted_rule_ids),
            "not_adopted_reason": self.not_adopted_reason,
            "defect_verdict": self.defect_verdict,
            "rejected_precedent_evidence_ids": list(self.rejected_precedent_evidence_ids),
            **({"adopted_precedent_ids": list(self.adopted_precedent_ids)} if self.adopted_precedent_ids else {}),
            **({"defect_evidence": {k: list(ids) for k, ids in self.defect_evidence}} if self.defect_evidence else {}),
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "KbAdoption":
        d = data or {}
        return cls(
            precedent_matched=d.get("precedent_matched") is True,
            precedent_id=str(d.get("precedent_id") or "").strip(),
            precedent_note=str(d.get("precedent_note") or "").strip(),
            adopted_rule_ids=_str_tuple(d.get("adopted_rule_ids")),
            not_adopted_reason=str(d.get("not_adopted_reason") or "").strip(),
            defect_verdict=str(d.get("defect_verdict") or "").strip(),
            rejected_precedent_evidence_ids=_str_tuple(d.get("rejected_precedent_evidence_ids")),
            adopted_precedent_ids=_str_tuple(d.get("adopted_precedent_ids")),
            defect_evidence=_evidence_pairs(d.get("defect_evidence")),
        )


def _evidence_pairs(value: Any) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    """{"1": ["E3"], "2": "E5"} → (("1", ("E3",)), ("2", ("E5",)));认不出的写法当没填。"""
    if not isinstance(value, Mapping):
        return ()
    pairs = ((str(k).strip(), _str_tuple(re.split(r"[,，、;；\s]+", v) if isinstance(v, str) else v))
             for k, v in value.items())
    return tuple((k, ids) for k, ids in pairs if k and ids)


@dataclass(frozen=True)
class ActionRiskCard:
    """处置动作量化风险卡片(与 common.action_risk.ActionRisk 对齐)。"""
    level: str = ""
    lock_level: str = ""
    est_duration: str = ""
    rollback_cost: str = ""
    replication_impact: str = ""
    peer_review_required: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level,
            "lock_level": self.lock_level,
            "est_duration": self.est_duration,
            "rollback_cost": self.rollback_cost,
            "replication_impact": self.replication_impact,
            "peer_review_required": self.peer_review_required,
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> Optional["ActionRiskCard"]:
        if not isinstance(data, Mapping) or not data:
            return None
        return cls(
            level=str(data.get("level") or "").strip(),
            lock_level=str(data.get("lock_level") or "").strip(),
            est_duration=str(data.get("est_duration") or "").strip(),
            rollback_cost=str(data.get("rollback_cost") or "").strip(),
            replication_impact=str(data.get("replication_impact") or "").strip(),
            peer_review_required=bool(data.get("peer_review_required", False)),
        )


@dataclass(frozen=True)
class ActionItem:
    """单条处置动作(挂钩已确证根因,带做法/理由/做完看什么/风险代价/人工标注,严格过门 3 与 D6 四条件)。"""
    priority: str
    owner: str
    text: str
    evidence_ids: Tuple[str, ...] = ()
    target: str = ""
    manual: bool = True
    kb_ref_id: str = ""
    kb_conditions: Tuple[str, ...] = ()
    risk: Optional[ActionRiskCard] = None
    rollback: str = ""
    verify: str = ""
    root_cause_id: str = ""
    role: str = ""
    why: str = ""
    risk_reason: str = ""
    kind: str = UNKNOWN_ACTION_FIELD
    executor: str = UNKNOWN_ACTION_FIELD
    approval: str = UNKNOWN_ACTION_FIELD
    candidate_id: str = ""
    note: str = ""

    def __post_init__(self):
        for name, valid in (("kind", ACTION_KINDS), ("executor", ACTION_EXECUTORS), ("approval", ACTION_APPROVALS)):
            raw = getattr(self, name)
            value = raw.strip() if isinstance(raw, str) else ""
            object.__setattr__(self, name, value if value in valid else UNKNOWN_ACTION_FIELD)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "priority": self.priority,
            "owner": self.owner,
            "text": self.text,
            "evidence_ids": list(self.evidence_ids),
            "target": self.target,
            "manual": self.manual,
            "kb_ref_id": self.kb_ref_id,
            "kb_conditions": list(self.kb_conditions),
            "risk": self.risk.to_dict() if self.risk else None,
            "rollback": self.rollback,
            "verify": self.verify,
            "kind": self.kind,
            "executor": self.executor,
            "approval": self.approval,
        }
        if self.root_cause_id:
            out["root_cause_id"] = self.root_cause_id
        if self.candidate_id:
            out["candidate_id"] = self.candidate_id
        if self.note:
            out["note"] = self.note
        if self.role:
            out["role"] = self.role
        if self.why:
            out["why"] = self.why
        if self.risk_reason:
            out["risk_reason"] = self.risk_reason
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ActionItem":
        return cls(
            priority=str(data.get("priority") or "").strip().upper(),
            owner=str(data.get("owner") or "").strip().lower(),
            text=str(data.get("text") or "").strip(),
            evidence_ids=_str_tuple(data.get("evidence_ids")),
            target=str(data.get("target") or "").strip(),
            manual=data.get("manual", True) is True,
            kb_ref_id=str(data.get("kb_ref_id") or "").strip(),
            kb_conditions=_str_tuple(data.get("kb_conditions")),
            risk=ActionRiskCard.from_dict(
                data.get("risk") if isinstance(data.get("risk"), Mapping) else None
            ),
            rollback=str(data.get("rollback") or "").strip(),
            verify=str(data.get("verify") or "").strip(),
            root_cause_id=str(data.get("root_cause_id") or "").strip(),
            role=str(data.get("role") or "").strip(),
            why=str(data.get("why") or "").strip(),
            risk_reason=str(data.get("risk_reason") or "").strip(),
            kind=data.get("kind"),
            executor=data.get("executor"),
            approval=data.get("approval"),
            candidate_id=str(data.get("candidate_id") or "").strip(),
            note=str(data.get("note") or "").strip(),
        )


@dataclass(frozen=True)
class HealthIssue:
    """巡检异常条目(用于 status=='issues_found')。"""
    severity: str
    title: str
    impact: str
    action: str
    evidence_ids: Tuple[str, ...] = ()
    exemption_code: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "title": self.title,
            "impact": self.impact,
            "action": self.action,
            "evidence_ids": list(self.evidence_ids),
            "exemption_code": self.exemption_code,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HealthIssue":
        return cls(
            severity=str(data.get("severity") or "P2").strip().upper(),
            title=str(data.get("title") or "").strip(),
            impact=str(data.get("impact") or "").strip(),
            action=str(data.get("action") or "").strip(),
            evidence_ids=_str_tuple(data.get("evidence_ids")),
            exemption_code=str(data.get("exemption_code") or "").strip(),
        )


@dataclass(frozen=True)
class ObservationItem:
    """观察项(最多 5 条,不构成根因但可留待关注)。"""
    metric: str
    value: str
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"metric": self.metric, "value": self.value, "note": self.note}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ObservationItem":
        return cls(
            metric=str(data.get("metric") or "").strip(),
            value=str(data.get("value") or "").strip(),
            note=str(data.get("note") or "").strip(),
        )


@dataclass(frozen=True)
class ExcludedHypothesis:
    """被证伪的假设(仅入 investigation_trace,不进正文)。"""
    hypothesis: str
    evidence_id: str = ""
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hypothesis": self.hypothesis,
            "evidence_id": self.evidence_id,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ExcludedHypothesis":
        return cls(
            hypothesis=str(data.get("hypothesis") or "").strip(),
            evidence_id=str(data.get("evidence_id") or "").strip(),
            reason=str(data.get("reason") or "").strip(),
        )


@dataclass(frozen=True)
class InvestigationTrace:
    """排查过程存档(正文严禁展开,仅追问「看排查过程」时由 trace 子命令零连库输出)。"""
    triage_summary: str = ""
    branches_run: Tuple[str, ...] = ()
    excluded: Tuple[ExcludedHypothesis, ...] = ()
    kb_hits: Tuple[str, ...] = ()
    skipped_items: Tuple[str, ...] = ()
    timing_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "triage_summary": self.triage_summary,
            "branches_run": list(self.branches_run),
            "excluded": [x.to_dict() for x in self.excluded],
            "kb_hits": list(self.kb_hits),
            "skipped_items": list(self.skipped_items),
            "timing_ms": self.timing_ms,
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "InvestigationTrace":
        d = data or {}
        raw_excluded = d.get("excluded") or ()
        entries = raw_excluded if isinstance(raw_excluded, (list, tuple)) else (raw_excluded,)
        excl = tuple(ExcludedHypothesis.from_dict(x) for x in entries if isinstance(x, Mapping))
        timing = str(d.get("timing_ms") or "")
        return cls(
            triage_summary=str(d.get("triage_summary") or "").strip(),
            branches_run=_str_tuple(d.get("branches_run")),
            excluded=excl,
            kb_hits=_str_tuple(d.get("kb_hits")),
            skipped_items=_str_tuple(d.get("skipped_items")),
            timing_ms=int(timing) if timing.isascii() and timing.isdigit() and len(timing) <= 16 else 0,
        )


@dataclass(frozen=True)
class FollowupItem:
    """复查锚点(用于 diagnose.py recheck 定向只查 1–2 个原指标)。"""
    kind: str                       # lockwait / topsql / wait_event / table_bloat / session
    target: str                     # pid / sql_id / table_name / wait_class
    baseline_metric: str = ""
    baseline_value: Any = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "baseline_metric": self.baseline_metric,
            "baseline_value": self.baseline_value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FollowupItem":
        return cls(
            kind=str(data.get("kind") or "").strip().lower(),
            target=str(data.get("target") or "").strip(),
            baseline_metric=str(data.get("baseline_metric") or "").strip(),
            baseline_value=data.get("baseline_value"),
        )


@dataclass(frozen=True)
class StructuredJudgment:
    """模型提交给证据门的完整结构化判断(支持 1 个或多个已确证核心根因,或 1–3 个潜在根因)。"""
    status: str
    root_cause: Optional[RootCause] = None
    root_causes: Tuple[RootCause, ...] = ()
    secondary_cause: Optional[SecondaryCause] = None
    inconclusive: Optional[InconclusiveInfo] = None
    db_normal: Optional[DbNormalInfo] = None
    kb_adoption: KbAdoption = field(default_factory=KbAdoption)
    actions: Tuple[ActionItem, ...] = ()
    health_issues: Tuple[HealthIssue, ...] = ()
    observations: Tuple[ObservationItem, ...] = ()
    investigation_trace: InvestigationTrace = field(default_factory=InvestigationTrace)
    followups: Tuple[FollowupItem, ...] = ()
    data_interpretation: str = ""
    mechanism_notes: str = ""
    followup_prompt: str = ""
    facts: Tuple[str, ...] = ()        # 本轮其他技能核实的关键事实(转述进写作素材,不进证据门)

    def _primary_roots(self) -> Tuple[RootCause, ...]:
        """返回按影响排序的已确证核心根因列表(统一兼容 root_causes 列表与旧 root_cause 单对象),自动补齐 RC1..RCn。"""
        raw = list(self.root_causes)
        if not raw and self.root_cause is not None:
            raw = [self.root_cause]
        reserved = {rc.id for rc in raw if rc.id}
        out: list[RootCause] = []
        for i, rc in enumerate(raw, 1):
            if rc.id:
                out.append(rc)
            else:
                while f"RC{i}" in reserved:
                    i += 1
                reserved.add(f"RC{i}")
                out.append(replace(rc, id=f"RC{i}"))
        return tuple(out)

    def confirmed_root_causes(self) -> Tuple[RootCause, ...]:
        """按序返回提交的根因;status=='potential' 时即潜在根因(是否已确证以 status 为准)。"""
        roots = self._primary_roots()
        if self.secondary_cause is not None:
            index = len(roots) + 1
            occupied = {r.id for r in roots}
            while f"RC{index}" in occupied:
                index += 1
            return roots + (self.secondary_cause.as_root(f"RC{index}"),)
        return roots

    def to_dict(self) -> Dict[str, Any]:
        roots = self._primary_roots()
        out: Dict[str, Any] = {
            "status": self.status,
            "root_cause": self.root_cause.to_dict() if self.root_cause else (roots[0].to_dict() if len(roots) == 1 else None),
            "root_causes": [r.to_dict() for r in roots],
            "secondary_cause": self.secondary_cause.to_dict() if self.secondary_cause else None,
            "inconclusive": self.inconclusive.to_dict() if self.inconclusive else None,
            "db_normal": self.db_normal.to_dict() if self.db_normal else None,
            "kb_adoption": self.kb_adoption.to_dict(),
            "actions": [a.to_dict() for a in self.actions],
            "health_issues": [h.to_dict() for h in self.health_issues],
            "observations": [o.to_dict() for o in self.observations],
            "investigation_trace": self.investigation_trace.to_dict(),
            "followups": [f.to_dict() for f in self.followups],
        }
        if self.data_interpretation:
            out["data_interpretation"] = self.data_interpretation
        if self.mechanism_notes:
            out["mechanism_notes"] = self.mechanism_notes
        if self.followup_prompt:
            out["followup_prompt"] = self.followup_prompt
        if self.facts:
            out["facts"] = list(self.facts)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StructuredJudgment":
        rc_raw = data.get("root_cause")
        rcs_raw = data.get("root_causes")
        sc_raw = data.get("secondary_cause")
        inc_raw = data.get("inconclusive")
        dn_raw = data.get("db_normal")
        parsed_rcs = tuple(
            RootCause.from_dict(x) for x in (rcs_raw if isinstance(rcs_raw, list) else ())
            if isinstance(x, Mapping)
        )
        parsed_rc = RootCause.from_dict(rc_raw) if isinstance(rc_raw, Mapping) else (parsed_rcs[0] if len(parsed_rcs) == 1 else None)
        return cls(
            status=str(data.get("status") or "").strip().lower(),
            root_cause=parsed_rc,
            root_causes=parsed_rcs,
            secondary_cause=SecondaryCause.from_dict(sc_raw) if isinstance(sc_raw, Mapping) else None,
            inconclusive=InconclusiveInfo.from_dict(inc_raw) if isinstance(inc_raw, Mapping) else None,
            db_normal=DbNormalInfo.from_dict(dn_raw) if isinstance(dn_raw, Mapping) else None,
            kb_adoption=KbAdoption.from_dict(
                data.get("kb_adoption") if isinstance(data.get("kb_adoption"), Mapping) else None
            ),
            actions=tuple(ActionItem.from_dict(x) for x in (data.get("actions") or ()) if isinstance(x, Mapping)),
            health_issues=tuple(
                HealthIssue.from_dict(x) for x in (data.get("health_issues") or ()) if isinstance(x, Mapping)
            ),
            observations=tuple(
                ObservationItem.from_dict(x) for x in (data.get("observations") or ()) if isinstance(x, Mapping)
            ),
            investigation_trace=InvestigationTrace.from_dict(
                data.get("investigation_trace") if isinstance(data.get("investigation_trace"), Mapping) else None
            ),
            followups=tuple(
                FollowupItem.from_dict(x) for x in (data.get("followups") or ()) if isinstance(x, Mapping)
            ),
            data_interpretation=str(data.get("data_interpretation") or "").strip(),
            mechanism_notes=str(data.get("mechanism_notes") or "").strip(),
            followup_prompt=str(data.get("followup_prompt") or "").strip(),
            facts=relayed_facts.parse(data.get("facts")),
        )
