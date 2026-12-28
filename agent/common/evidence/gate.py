"""通用证据门(EvidenceGate) —— 五道硬校验 + D3 退回上限 + D6 四条件参数放行。

五道硬校验(对齐 RULINGS 第十/十一节):
  1. 已确证核心根因闸: confirmed 允许 1 个及以上与问题强相关的核心根因(按影响排序,均须点名对象、
     不含未确证原因/候选列表措辞);诊断类回答严禁附带与根因无关的观察项(健康检查保留 observations ≤ 5);
     potential(v1.6.1)允许 1–3 个潜在根因,每个点名对象、引本次实测证据,可挂 P0/P1;
     inconclusive 必填 3 项且仅 1 个下一步动作(禁 P0/P1);
  2. 确证四条件闸: 每一个已确证核心根因均须通过 exists / time_match / magnitude / chain_closed 四条件,
     且全引台账 measured+confirmed 真实证据;潜在根因不要求四条件齐全,但所引对象须出现在所引实测证据里,
     已填的条件证据也须是真实实测;
  3. 建议可靠性、根因挂钩与 D6 四条件放行闸:
     - 取消 P0/P1 数量上限,改为每条高优建议必须挂钩某个已确证根因、引用台账实测证据,禁可观测开关/环境事实/系统 SQL;
     - 清单内参数写法违规静态拦截不动;清单外参数仅在同时满足 D6 全部 4 条件时放行;
  4. 知识库采用与反向禁令闸: 高分已确认先例/强制规范未采用须说明理由,触犯先例 anti_patterns 且未证伪则拦住;
  5. 引用真实性闸: 所有 kb_ref_id / precedent_id / adopted_rule_ids 必须真实存在(防模型编造编号)。
"""
from __future__ import annotations

import datetime as _dt
import pathlib
import re
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import guc_policy
from ..kb import catalog as kbcatalog
from ..kb import supersede as kbsup
from ..kb import version_facts
from ..kb import versions as kbversions
from . import action_policy, defect_claim, grounding, health_disposal, kb_policy, param_rollback, platform_action, wl_proposals
# 退回提示里的现成确证组合、还差哪一条与台账摘录顺序(v1.7.2 rc7 起在这里,rc9 搬到 proof_combo 并推广),照旧从 gate 导出
from .proof_combo import (  # noqa: F401
    PROOF_HINT, ProofGap, ReadyProof, breakdown_proof, excerpt_items, gap_hint_lines, proof_gap, proof_hint_lines, ready_proof,
)
from .ledger import EvidenceItem, EvidenceLedger
from .schema import (
    MAX_POTENTIAL_CAUSES,
    ROOTED_STATUSES,
    VALID_PRIORITIES,
    VALID_STATUSES,
    ActionItem,
    StructuredJudgment,
)

# 诊断类结论:不附带与问题无关的观察项
_DIAG_STATUSES = ("confirmed", "potential", "db_normal", "inconclusive")

MAX_RETRIES = 2
MAX_OBSERVATIONS = 5
HIGH_SCORE_PRECEDENT = kb_policy.HIGH_SCORE_PRECEDENT

# 根因标题里点名具体对象的常见形态(若 primary_object 为空时的兜底识别)
_CONCRETE_OBJ_RE = re.compile(
    r"(?:pid\s*=\s*\d+|会话\s*\d+|sql_id|unique_sql_id|[a-zA-Z_][\w$]*\.[a-zA-Z_][\w$]*"
    r"|[a-zA-Z][a-zA-Z0-9_-]{2,}|idx_[a-zA-Z0-9_]+|lc_collate|排序规则|发版|DDL|索引|语句|事务|表|批处理|作业)",
    re.I,
)

# 禁止进正文/动作的系统 SQL
_SYS_SQL_RE = re.compile(
    r"\b(?:select\s+.{0,80}\bfrom\s+(?:pg_|gs_|dbe_perf\.|information_schema\.)"
    r"|pg_terminate_backend\s*\(|pg_cancel_backend\s*\(|(?:pg_catalog\.)?set_config\s*\()",
    re.I | re.S,
)

# 纯环境事实描述(不应编入 P0/P1 处置)
_NON_ACTION_FACT_RE = re.compile(
    r"^(?:当前(?:环境|实例|版本|主备|备机)|实例(?:为|采用|运行在)|系统版本(?:为|是))",
)

@dataclass(frozen=True)
class GateViolation:
    field: str
    rule: str
    message: str

    def to_dict(self) -> Dict[str, str]:
        return {"field": self.field, "rule": self.rule, "message": self.message}


@dataclass(frozen=True)
class GateResult:
    ok: bool
    violations: Tuple[GateViolation, ...] = ()
    retry_count: int = 0
    must_degrade: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "retry_count": self.retry_count,
            "must_degrade": self.must_degrade,
            "violations": [v.to_dict() for v in self.violations],
        }


MECHANISM_ONLY_HINT = "本次只退回了根因的机制表述：处置未被退回，可原样保留，只改机制表述（db_mechanism）。"
_MECHANISM_FIELDS = ("db_mechanism", "mechanism")


def mechanism_only_hint(violations) -> str:
    """证据门只退回根因的机制表述(因果 / 机制类)时给退回提示加这一句。

    退回提示随后只列模板处置编号,模型容易以为处置也被退回,把自己写对的处置一起丢掉(v1.6.2 盲测)。"""
    fields = [str(getattr(v, "field", "")).rsplit(".", 1)[-1] for v in violations]
    return MECHANISM_ONLY_HINT if fields and all(f in _MECHANISM_FIELDS for f in fields) else ""


def _today_str(today: str = "") -> str:
    return today.strip() or _dt.date.today().isoformat()


def _extract_kernel_version_str(raw: str) -> str:
    """从 version() 原文优先提取 GaussDB/openGauss 版本号,避免误取前导 PostgreSQL 9.2.4。
    写法与知识库版本比较同一套(kb/versions.kernel_release):SPC 不分大小写、字母后缀(SPC2000b)保留。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return kbversions.kernel_release(text) or text


def _extract_env_version(env_profile: Any) -> str:
    if env_profile is None:
        return ""
    if isinstance(env_profile, Mapping):
        vl = env_profile.get("version_layer")
        if isinstance(vl, Mapping):
            for k in ("patch", "major"):
                v = str(vl.get(k) or "").strip()
                if v:
                    return v
        for k in ("version", "version_short", "engine_version", "version_raw"):
            v = str(env_profile.get(k) or "").strip()
            if v:
                return _extract_kernel_version_str(v)
        fp = env_profile.get("fingerprint")
        if isinstance(fp, Mapping):
            return _extract_kernel_version_str(str(fp.get("version_raw") or ""))
        return ""
    vl = getattr(env_profile, "version_layer", None)
    if vl is not None:
        for attr in ("patch", "major"):
            val = getattr(vl, attr, None)
            if val:
                return str(val).strip()
    for attr in ("version", "version_short", "engine_version"):
        val = getattr(env_profile, attr, None)
        if val:
            return _extract_kernel_version_str(str(val))
    fp = getattr(env_profile, "fingerprint", None)
    if fp is not None:
        return _extract_kernel_version_str(str(getattr(fp, "version_raw", "") or ""))
    return ""


def _resolve_catalog(
    catalog: Optional[kbcatalog.Catalog],
    kb_dir: Optional[pathlib.Path],
) -> Optional[kbcatalog.Catalog]:
    if catalog is not None:
        return catalog
    if kb_dir is not None and pathlib.Path(kb_dir).is_dir():
        try:
            return kbcatalog.load(pathlib.Path(kb_dir))
        except (OSError, ValueError, RuntimeError) as exc:
            import sys as _sys
            print("warn: 证据门加载知识库目录失败(%s)" % exc, file=_sys.stderr)
            return None
    return None


def _find_kb_record(
    ref_id: str,
    cat: Optional[kbcatalog.Catalog],
    ledger: EvidenceLedger,
) -> Tuple[Optional[kbcatalog.Entry], Optional[Mapping[str, Any]]]:
    """在 catalog 与 ledger.kb_hits 中查找知识库条目。"""
    return kb_policy.resolve_reference(ref_id, ledger, cat)


# ---------------------------------------------------------------- 门 1: 已确证核心根因闸(不限个数,禁未确证与无关发现)

def _has_contradicting_fault_evidence(ledger: EvidenceLedger) -> bool:
    """当台账已有确证的活跃阻塞链或显著高负载异常候选时，禁止判定为 healthy / db_normal。"""
    from ..triage.candidates import candidate_causes
    if candidate_causes(ledger.items, query_text=ledger.query_text, eval_window=ledger.eval_window,
                        topics=ledger.topics):
        return True
    past = grounding.historical_question(ledger.query_text)
    in_win_mode = (ledger.eval_window or {}).get("mode") == "window"
    for it in ledger.items:
        if it.kind != "measured" or not it.confirmed:
            continue
        if it.source == "triage.lock_chain" and not past:
            timed_ok = (not in_win_mode) or bool(it.ts and grounding._in_window(it.ts, ledger.eval_window))
            if timed_ok and (it.metric == "lock_cycle" or (isinstance(it.value, (int, float)) and it.value > 0)):
                return True
        if it.source == "triage.time_model" and it.metric == "db_ms_per_s":
            if (isinstance(it.value, (int, float)) and isinstance(it.baseline, (int, float))
                    and it.baseline > 0 and it.value >= max(20.0, it.baseline * 2.0)):
                return True
    return False


def _check_issues_found(ledger: EvidenceLedger, judgment: StructuredJudgment, violations: List[GateViolation]) -> None:
    ev_map = ledger.by_id()
    if not judgment.health_issues:
        violations.append(GateViolation("health_issues", "gate1.issues_required", "status=issues_found 必须提供 health_issues 列表"))
    for idx, hi in enumerate(judgment.health_issues):
        if not hi.title or not hi.impact or not hi.action or _SYS_SQL_RE.search(hi.action):
            violations.append(GateViolation(f"health_issues[{idx}]", "gate1.issue_fields", "请交代实测异常、影响与安全的处置建议"))
        if not hi.evidence_ids or any(not _is_measured_confirmed(eid, ev_map) for eid in hi.evidence_ids):
            violations.append(GateViolation(
                "health_issues[%d].evidence_ids" % idx, "gate1.issue_evidence",
                "巡检异常「%s」必须引用台账中真实已证实的证据编号" % hi.title,
            ))


def _check_gate1_single_root(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    violations: List[GateViolation],
) -> None:
    if judgment.status not in VALID_STATUSES:
        violations.append(GateViolation("status", "gate1.status", "status=%r 非法,必须为 %s 之一" % (judgment.status, "/".join(VALID_STATUSES))))
        return
    if judgment.status in _DIAG_STATUSES and judgment.observations:
        violations.append(GateViolation(
            "observations", "gate1.diag_no_unrelated_observations",
            "诊断类回答不允许附带与本次问题无关的观察项(共 %d 条);无关发现仅留结论包或待健康检查时再报" % len(judgment.observations),
        ))
    elif judgment.status not in _DIAG_STATUSES and len(judgment.observations) > MAX_OBSERVATIONS:
        violations.append(GateViolation("observations", "gate1.observations_cap", "观察项共 %d 条,超过上限 %d 条" % (len(judgment.observations), MAX_OBSERVATIONS)))
    if judgment.status in ("healthy", "db_normal") and _has_contradicting_fault_evidence(ledger):
        violations.append(GateViolation("status", "gate1.contradicts_evidence", "台账已存在明确的阻塞或异常高负载实测证据，不能判定为正常或无异常"))
    if judgment.status == "confirmed":
        _check_confirmed_roots(judgment, ledger.by_id(), violations)
    elif judgment.status == "potential":
        _check_potential_roots(judgment, ledger.by_id(), violations)
    elif judgment.status == "inconclusive":
        _check_inconclusive(judgment, violations)
    elif judgment.status == "db_normal":
        if judgment.db_normal is None or not judgment.db_normal.summary:
            violations.append(GateViolation("db_normal", "gate1.db_normal_summary", "status=db_normal 必须填写 db_normal.summary"))
        if any(a.priority in ("P0", "P1") for a in judgment.actions):
            violations.append(GateViolation("actions", "gate1.db_normal_no_high", "数据库侧正常时禁止输出 P0/P1 数据库变更动作"))
    elif judgment.status == "healthy" and (judgment.health_issues or any(a.priority in ("P0", "P1") for a in judgment.actions)):
        violations.append(GateViolation("actions", "gate1.healthy_no_high", "巡检无待处理异常时不能报告异常或要求紧急处置"))
    elif judgment.status == "issues_found":
        _check_issues_found(ledger, judgment, violations)


def _check_confirmed_roots(judgment, ev_map, violations):
    roots = judgment.confirmed_root_causes()
    if not roots:
        violations.append(GateViolation(
            "root_causes", "gate1.missing_root",
            "status=confirmed 必须提供至少 1 个已确证核心根因(root_causes 或 root_cause)",
        ))
    for idx, rc in enumerate(roots):
        prefix = "root_causes[%d]" % idx if len(roots) > 1 else "root_cause"
        if not rc.title:
            violations.append(GateViolation(prefix + ".title", "gate1.missing_root", "核心根因缺少标题(title)"))
            continue
        if not rc.primary_object and not _CONCRETE_OBJ_RE.search(rc.title):
            violations.append(GateViolation(
                prefix + ".primary_object", "gate1.primary_object_required",
                "核心根因必须点名到具体对象(会话号/应用/SQL/表/变更/排序规则等),不能只写笼统类别",
            ))
        if not rc.app_view:
            violations.append(GateViolation(prefix + ".app_view", "gate1.app_view", "根因缺少应用视角说明(app_view)"))
        if not rc.db_mechanism:
            violations.append(GateViolation(prefix + ".db_mechanism", "gate1.db_mechanism", "根因缺少数据库机制说明(db_mechanism)"))
        if not rc.evidence_ids:
            violations.append(GateViolation(prefix + ".evidence_ids", "gate1.evidence_ids", "根因必须引用至少 1 条实测证据编号"))
    # 兼容旧调用方传 secondary_cause 时校验实测证据(不再设 30% 硬门槛)
    sc = judgment.secondary_cause
    if sc is not None and sc.title:
        if not sc.evidence_ids or any(
            (eid not in ev_map) or (not ev_map[eid].confirmed) or (ev_map[eid].kind != "measured")
            for eid in sc.evidence_ids
        ):
            violations.append(GateViolation(
                "secondary_cause.evidence_ids", "gate1.secondary_evidence",
                "附加已确证根因必须全部引用台账中已证实的实测证据(kind=measured, confirmed=True)",
            ))


def _check_potential_roots(judgment, ev_map, violations):
    """潜在根因:1–3 个,按可能性排序;每个点名对象、引本次实测证据。还差什么由 missing 写明(不写时素材按缺的条件补)。"""
    roots = judgment.confirmed_root_causes()
    if not roots:
        violations.append(GateViolation(
            "root_causes", "gate1.missing_root",
            "status=potential 必须提供 1–%d 个潜在根因(root_causes)" % MAX_POTENTIAL_CAUSES,
        ))
    elif len(roots) > MAX_POTENTIAL_CAUSES:
        violations.append(GateViolation(
            "root_causes", "gate1.potential_max",
            "潜在根因共 %d 个,最多 %d 个;按可能性只保留最有实测支撑的几个" % (len(roots), MAX_POTENTIAL_CAUSES),
        ))
    for idx, rc in enumerate(roots):
        prefix = "root_causes[%d]" % idx
        if not rc.title:
            violations.append(GateViolation(prefix + ".title", "gate1.missing_root", "潜在根因缺少标题(title)"))
            continue
        if not rc.primary_object and not _CONCRETE_OBJ_RE.search(rc.title):
            violations.append(GateViolation(
                prefix + ".primary_object", "gate1.primary_object_required",
                "潜在根因也必须点名到具体对象(会话号/应用/SQL/表/变更等),不能只写笼统类别",
            ))
        bad = [eid for eid in rc.evidence_ids if not _is_measured_confirmed(eid, ev_map)]
        if not rc.evidence_ids or bad:
            violations.append(GateViolation(
                prefix + ".evidence_ids", "gate1.potential_evidence",
                "潜在根因必须引用本次台账里已证实的实测证据%s;没有实测支撑的猜测不能写" % (
                    (":无效编号 " + ", ".join(bad)) if bad else ""),
            ))


def _check_inconclusive(judgment, violations):
    inc = judgment.inconclusive
    if inc is None:
        violations.append(GateViolation("inconclusive", "gate1.inconclusive_fields", "status=inconclusive 必须提供 inconclusive 三项"))
    else:
        if not inc.confirmed_so_far:
            violations.append(GateViolation("inconclusive.confirmed_so_far", "gate1.inconclusive_fields", "缺少 confirmed_so_far(已确认到哪一步)"))
        if not inc.missing_evidence:
            violations.append(GateViolation("inconclusive.missing_evidence", "gate1.inconclusive_fields", "缺少 missing_evidence(还差哪一样证据)"))
        if not inc.next_step:
            violations.append(GateViolation("inconclusive.next_step", "gate1.inconclusive_fields", "缺少 next_step(一个下一步动作)"))
    high = [a for a in judgment.actions if a.priority in ("P0", "P1")]
    if high:
        violations.append(GateViolation("actions", "gate1.inconclusive_no_high", "证据不足时禁止输出 P0/P1 处置动作"))
    if len(judgment.actions) > 1:
        violations.append(GateViolation("actions", "gate1.inconclusive_one_step", "证据不足时最多允许 1 条下一步排查动作"))


# ---------------------------------------------------------------- 门 2: 确证四条件闸

def _is_measured_confirmed(eid: str, ev_map: Mapping[str, EvidenceItem]) -> bool:
    it = ev_map.get(eid)
    return it is not None and it.kind == "measured" and it.confirmed


def _check_gate2_potential(ledger: EvidenceLedger, judgment: StructuredJudgment, violations: List[GateViolation]) -> None:
    """潜在根因不要求四条件齐全;所指对象须出现在所引实测里,已填的条件证据须是真实实测,不能是已排除的假设。"""
    ev_map = ledger.by_id()
    for idx, rc in enumerate(judgment.confirmed_root_causes()):
        prefix = "root_causes[%d]" % idx
        direct = grounding.entries(rc.evidence_ids, ledger)
        if direct and not grounding.supports_root_object(rc, direct):
            violations.append(GateViolation(prefix + ".primary_object", "gate2.causal_support",
                                            "潜在根因所指对象没有出现在所引实测记录里"))
        if any(ex.hypothesis == rc.title for ex in judgment.investigation_trace.excluded):
            violations.append(GateViolation(prefix, "gate2.excluded", "该原因已在本次诊断中排除"))
        bad = [eid for eid in rc.confirm_check.all_ids() if not _is_measured_confirmed(eid, ev_map)]
        if bad:
            violations.append(GateViolation(prefix + ".confirm_check", "gate2.measured_only",
                                            "潜在根因的条件证据引用了无效/非实测编号: %s" % ", ".join(bad)))


def _check_gate2_confirm_four(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    violations: List[GateViolation],
) -> None:
    if judgment.status == "potential":
        _check_gate2_potential(ledger, judgment, violations)
        return
    if judgment.status != "confirmed":
        return
    roots = judgment.confirmed_root_causes()
    if not roots:
        return
    ev_map = ledger.by_id()
    for idx, rc in enumerate(roots):
        prefix = "root_causes[%d]" % idx if len(roots) > 1 else "root_cause"
        for field, detail in grounding.proof_errors(rc, ledger):
            violations.append(GateViolation(f"{prefix}.{field}", "gate2.causal_support", detail))
        if any(ex.hypothesis == rc.title for ex in judgment.investigation_trace.excluded):
            violations.append(GateViolation(prefix, "gate2.excluded", "该根因已在本次诊断中排除"))
        bad_rc = [eid for eid in rc.evidence_ids if not _is_measured_confirmed(eid, ev_map)]
        if bad_rc:
            violations.append(GateViolation(
                "%s.evidence_ids" % prefix, "gate2.measured_only",
                "根因 %s 引用了不存在或非已证实实测的证据: %s" % (rc.id or prefix, ", ".join(bad_rc)),
            ))

        cc = rc.confirm_check
        checks = (
            ("exists_ids", "存在性", cc.exists_ids),
            ("time_match_ids", "时间吻合", cc.time_match_ids),
            ("magnitude_ids", "量级贡献", cc.magnitude_ids),
            ("chain_closed_ids", "因果闭环", cc.chain_closed_ids),
        )
        for field_name, label, ids in checks:
            if not ids:
                violations.append(GateViolation(
                    "%s.confirm_check.%s" % (prefix, field_name), "gate2.four_conditions",
                    "根因 %s 确证四条件缺少「%s」(%s);未过四条件的根因不能写进结论" % (rc.id or prefix, label, field_name),
                ))
                continue
            bad = [eid for eid in ids if not _is_measured_confirmed(eid, ev_map)]
            if bad:
                violations.append(GateViolation(
                    "%s.confirm_check.%s" % (prefix, field_name), "gate2.measured_only",
                    "根因 %s 确证「%s」引用了无效/非实测证据: %s" % (rc.id or prefix, label, ", ".join(bad)),
                ))


# ---------------------------------------------------------------- 门 3: P 级硬规则 + D6 参数四条件

def _entry_mentions_param(param, entry, hit):
    row = entry.meta if entry else hit or {}
    parts = [entry.title, entry.summary] if entry else []
    parts.extend(row.get(key) for key in ("title", "summary", "rule", "action"))
    sections = row.get("sections") or {}
    if isinstance(sections, Mapping):
        parts.extend(v for k, v in sections.items() if k in ("处置", "操作步骤", "处置步骤", "适用场景", "摘要"))
    return any(name == param for part in parts if part
               for name, _ in guc_policy.recommendations(str(part)))


_CONDITION_SPLIT = re.compile(r"[，,。；;！？!?\n]|并且|而且|同时|且")
_CONDITION_FILLER = re.compile(r"仅限|仅在|仅当|只有|必须|需要|需在|临时执行|方可执行|通过后|通过|完成|之后|"
                               r"临时|执行|原文|应当|需先|先经|经由|(?<!未)经|的")
_CLOCK = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
_WINDOW = re.compile(r"窗口|低峰|停机|夜间|夜班|时段|作业期间|批次期间|[0-2]?\d:[0-5]\d")
_CLOCK_RANGE = re.compile(f"({_CLOCK.pattern})\\s*(?:至|到|[-~—–～])\\s*({_CLOCK.pattern})")
_WINDOW_WAIVER = re.compile(r"(?:无需|无须|不用|不需|不必|不在|无视|跳过|取消|不限于?|不受).{0,10}"
                           r"(?:窗口|低峰|时段|夜间|停机)|(?:全天|随时)(?:均可|都可以|直接)")


def _condition_parts(values):
    from ..kb.text import normalize

    for value in values:
        text = normalize(value)
        text = re.sub(r"未经([^，,。；;]{1,16}?(?:批准|审批))不得执行", r"\1", text)
        for part in _CONDITION_SPLIT.split(text):
            part = _CONDITION_FILLER.sub("", part).strip(" 后在")
            if part:
                yield part


def _condition_matches_declared(declared, action):
    required = tuple(_condition_parts(declared))
    submitted = set(_condition_parts(action.kb_conditions))
    if not any(_WINDOW.search(part) for part in required) or not set(required).issubset(submitted):
        return False
    if action_policy.approval_conflicts(action):
        return False
    # 声明相同窗口后，不能在正文或另一项条件里换成相反窗口。
    terms = "。".join(required)
    body = "。".join((*action.kb_conditions, action.text))
    if _WINDOW_WAIVER.search(body) and not _WINDOW_WAIVER.search(terms):
        return False
    for expected, opposite in ((r"夜间|夜班", r"白天|日间|日班"), (r"低峰", r"高峰"), (r"停机", r"不停机")):
        if re.search(expected, terms) and re.search(opposite, body) and not re.search(opposite, terms):
            return False
    times = set(_CLOCK.findall(terms))
    if times and set(_CLOCK.findall(body)) - times:
        return False
    ranges = set(_CLOCK_RANGE.findall(terms))
    return not ranges or not (set(_CLOCK_RANGE.findall(body)) - ranges)


def _declared_conditions(meta, hit):
    sections = meta.get("sections") or {}
    value = meta.get("action_conditions") or (hit or {}).get("action_conditions") or tuple(
        sections[k] for k in ("处置前提", "适用条件", "变更窗口") if isinstance(sections, Mapping) and sections.get(k))
    if value:
        return (value,) if isinstance(value, str) else tuple(v for v in value if isinstance(v, str))
    return ()


def _is_entry_superseded(meta: Mapping[str, Any], hit: Optional[Mapping[str, Any]]) -> bool:
    if kbsup.fully_superseded(meta):
        return True
    for src in (meta, hit or {}):
        st = str(src.get("status") or "").strip().lower()
        if st in ("superseded", "deprecated", "archived"):
            return True
        if src.get("superseded_by"):
            return True
    return False


def _d6_source_error(field, param, ref, entry, hit, meta, today):
    kind = entry.type if entry else hit.get("type") or hit.get("kind")
    if meta.get("docset") or kind == "product":
        return GateViolation(field, "gate3.guc_d6_source", f"{ref} 不是管理员导入的规范、手册或案例")
    if (entry and entry.archived) or hit.get("archived") or _is_entry_superseded(meta, hit):
        return GateViolation(field, "gate3.guc_d6_superseded", f"{ref} 已归档或被取代")
    expiry = str(meta.get("expires_at") or hit.get("expires_at") or "")[:10]
    if expiry and expiry < today:
        return GateViolation(field, "gate3.guc_d6_expired", f"{ref} 已于 {expiry} 过期")
    if kind not in ("norm", "rule", "runbook", "case"):
        return GateViolation(field, "gate3.guc_d6_type", f"参数 {param} 只接受现行规范、手册或已确认案例")
    verified = (entry.verification if entry else "") or meta.get("conclusion") or meta.get("verification")
    if kind == "case" and verified != "已确认":
        return GateViolation(field, "gate3.guc_d6_unconfirmed_case", f"案例 {ref} 不是已确认结论")
    return None


def _d6_version_error(field, ref, meta, hit, env_version):
    applies = meta.get("applies") if isinstance(meta.get("applies"), Mapping) else {}
    versions = applies.get("versions") or meta.get("versions") or hit.get("versions")
    if versions and not env_version:
        return GateViolation(field, "gate3.guc_d6_version_unknown", f"{ref} 限定了版本，当前实例版本未知")
    if versions and kbversions.version_matches(versions, env_version) is not True:
        return GateViolation(field, "gate3.guc_d6_version_mismatch", f"{ref} 的版本范围 {versions} 不含 {env_version}")
    return None


def _check_d6_unlisted_param(idx, action, param, cat, ledger, env_version, today):
    field = f"actions[{idx}]"
    ref = action.kb_ref_id
    if not ref:
        return GateViolation(field + ".kb_ref_id", "gate3.guc_d6_no_ref", f"清单外参数 {param} 必须引用本地知识库依据")
    entry, hit = _find_kb_record(ref, cat, ledger)
    if entry is None and not hit:
        return GateViolation(field + ".kb_ref_id", "gate3.guc_d6_missing_kb", f"参数 {param} 的知识库编号 {ref} 不存在")
    hit = hit or {}
    meta = entry.meta if entry else hit
    error = (_d6_source_error(field + ".kb_ref_id", param, ref, entry, hit, meta, today)
             or _d6_version_error(field + ".kb_ref_id", ref, meta, hit, env_version))
    if error:
        return error
    if not _entry_mentions_param(param, entry, hit):
        return GateViolation(field + ".kb_ref_id", "gate3.guc_d6_param_unrelated", f"{ref} 未提供调整 {param} 的正向依据")
    if not action.manual:
        return GateViolation(field + ".manual", "gate3.guc_d6_manual_required", f"清单外参数 {param} 须明确人工执行")
    if not _condition_matches_declared(_declared_conditions(meta, {} if entry else hit), action):
        return GateViolation(field + ".kb_conditions", "gate3.guc_d6_conditions_missing",
                             f"清单外参数 {param} 的范围、窗口与审批要求必须对应条目 {ref} 的适用条件")
    if action.kind != "调参数" or action_policy.parameter_name(action.target) != param:
        return GateViolation(field + ".target", "gate3.guc_d6_target", f"请以独立的调参数建议明确 {ref} 准许的参数 {param}")
    if action.executor != "DBA" or action.approval != action_policy.GRANTED:
        return GateViolation(field + ".approval", "gate3.guc_d6_approval",
                             f"清单外参数 {param} 需由 DBA 人工执行，并已取得此项变更的审批")
    return None


def _check_action_support(act, field, roots, status, ledger, violations, kb_sources):
    root = grounding.resolve_action_root(act, roots, ledger)
    binding = status in ROOTED_STATUSES
    if status not in (*ROOTED_STATUSES, "issues_found") and (
            act.kind not in ("未知", "复查观察", "加监控") or action_policy.advice_operations(act)):
        violations.append(GateViolation(field + ".root_cause_id", "gate3.action_unlinked_root",
                                        "变更须关联已确证的根因或巡检异常"))
    if (binding or act.root_cause_id) and root is None:
        violations.append(GateViolation(field + ".root_cause_id", "gate3.action_unlinked_root",
                                        "请指明建议所针对的已确证根因"))
    actual_ids = act.evidence_ids or (root.evidence_ids if root else ())
    if (set(actual_ids) - set(ledger.measured_confirmed_ids())
            or not actual_ids and (binding or act.priority in ("P0", "P1"))):
        violations.append(GateViolation(field + ".evidence_ids", "gate3.high_evidence",
                                        "建议须引用真实且已确证的实测证据"))
    if root is not None:
        # 已确证根因只放在 evidence_ids 的别的对象的读数,处置不能借它的对象(v1.7.2 rc9,见 grounding._scope_ids)
        error = grounding.action_scope_error(act, root, ledger, kb_sources=kb_sources, confirmed=status == "confirmed")
        if error:
            violations.append(GateViolation(field, "gate3.action_scope", error))
    if binding or act.priority in ("P0", "P1"):
        card = act.risk
        risk = act.risk_reason or (card and (card.rollback_cost or card.replication_impact
                                            or card.lock_level or grounding.duration_basis(act, ledger)))
        for key, value in (("why", act.why), ("verify", act.verify), ("risk_reason", risk), ("manual", act.manual)):
            if not value:
                violations.append(GateViolation(f"{field}.{key}", "gate3.action_elements",
                                                f"建议缺少理由、验证方式、风险代价或人工执行说明，请补齐 {key}"))


def _check_gate3_actions_and_guc(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    cat: Optional[kbcatalog.Catalog],
    env_version: str,
    today: str,
    violations: List[GateViolation],
) -> None:
    roots = judgment.confirmed_root_causes() if judgment.status in ROOTED_STATUSES else ()

    for idx, act in enumerate(judgment.actions):
        fld = "actions[%d]" % idx
        if act.priority and act.priority not in VALID_PRIORITIES:
            violations.append(GateViolation(fld + ".priority", "gate3.priority", "非法优先级: %s" % act.priority))
        if not act.text:
            violations.append(GateViolation(fld + ".text", "gate3.empty_text", "处置动作正文为空"))
            continue

        if _SYS_SQL_RE.search(act.text):
            violations.append(GateViolation(fld + ".text", "gate3.no_sys_sql", "处置动作严禁输出系统 SQL 或内部函数调用"))

        is_high = act.priority in ("P0", "P1")
        sources = kb_policy.action_sources(act, judgment.kb_adoption, ledger, cat, env_version, today)
        _check_action_support(act, fld, roots, judgment.status, ledger, violations, sources)
        if judgment.status == "issues_found":
            error = grounding.issue_scope_error(act, judgment.health_issues, ledger, sources)
            if error:
                violations.append(GateViolation(fld, "gate3.action_scope", error))
        violations.extend(GateViolation(f"{fld}.{key}", rule, message)
                          for key, rule, message in action_policy.field_errors(act))
        # 本环境内核不支持的处置语句(v1.7.7 P5,例如 openGauss 5.0.3 没有 SET LOGGED):退回改写成可执行的做法
        violations.extend(GateViolation(fld + ".text", "gate3.action_version", message) for message in
                          version_facts.action_problems("。".join((act.text, act.rollback)), ledger.env_summary))
        if is_high:
            if _NON_ACTION_FACT_RE.match(act.text) and not act.target:
                violations.append(GateViolation(
                    fld + ".text", "gate3.no_env_fact_in_high",
                    "禁止把环境事实说明编入 %s 处置动作" % act.priority,
                ))

        # 回退到变更记录里的旧值是撤销一次变更:条件齐了豁免 B 类作用域写法,写成回退却缺条件的明确退回(v1.7.0)
        root = grounding.resolve_action_root(act, roots, ledger)
        cited = act.evidence_ids + (tuple(grounding.root_ids(root)) if root else ())
        exempt, problems = param_rollback.review(act, ledger, cited)
        violations.extend(GateViolation(f"{fld}.{key}", param_rollback.RULE, message) for key, message in problems)
        _check_action_parameters(idx, act, cat, ledger, env_version, today, violations, exempt=exempt)
        for detail in (act.verify, act.rollback, act.why, act.risk_reason):
            if detail and guc_policy.recommendations(detail):
                _check_action_parameters(idx, replace(act, text=detail), cat, ledger, env_version, today, violations,
                                         exempt=exempt)


def _check_action_parameters(idx, act, cat, ledger, env_version, today, violations, exempt=""):
    fld = f"actions[{idx}]"
    # 参数治理核验:清单内静态拦截不动,清单外走 D6 四条件
    discovered = {name for name, _ in guc_policy.recommendations(act.text)}
    target = action_policy.parameter_name(act.target) if act.kind == "调参数" else ""
    if target and discovered - {target}:
        violations.append(GateViolation(fld + ".target", "gate3.action_target", "正文的调参对象与所填参数名不同"))
    problems = {name: reason for name, _, reason in guc_policy.violations(act.text)}
    if target and target not in discovered:
        category = guc_policy.CATEGORY.get(target)
        if not category:
            problems[target] = ""
        elif not guc_policy.MARKERS[category].search(act.text):
            problems[target] = guc_policy.MARKER_TEXT[category]
    for param, reason in problems.items():
        if param == exempt and guc_policy.CATEGORY.get(param) == "B":
            continue                     # 回退到变更记录里的旧值(param_rollback 已核对),不要求写会话 / 表级作用域
        if param in guc_policy.CATEGORY:
            violations.append(GateViolation(fld + ".text", "gate3.guc_policy", f"参数 {param} 违反写法红线：{reason}"))
        else:
            issue = _check_d6_unlisted_param(idx, act, param, cat, ledger, env_version, today)
            if issue:
                violations.append(issue)

    # C 类可观测开关禁止编进 P0/P1(即使写了「需运维开启」也只能进 P2/INFO)
    if act.priority in ("P0", "P1"):
        low_text = act.text.lower()
        for obs_p in guc_policy.OBSERVABILITY:
            if re.search(r"\b" + re.escape(obs_p) + r"\b", low_text):
                violations.append(GateViolation(
                    fld + ".priority", "gate3.no_obs_switch_in_high",
                    "可观测开关 %s 严禁编入 %s 处置,请降级到 P2/INFO 监控建议" % (obs_p, act.priority),
                ))
                break


# ---------------------------------------------------------------- 门 5: 引用真实性闸

def _check_gate5_ref_authenticity(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    cat: Optional[kbcatalog.Catalog],
    violations: List[GateViolation],
) -> None:
    refs: List[Tuple[str, str]] = []
    if judgment.kb_adoption.precedent_id:
        refs.append(("kb_adoption.precedent_id", judgment.kb_adoption.precedent_id))
    for i, pid in enumerate(judgment.kb_adoption.adopted_precedent_ids):
        refs.append((f"kb_adoption.adopted_precedent_ids[{i}]", pid))
    for i, rid in enumerate(judgment.kb_adoption.adopted_rule_ids):
        refs.append(("kb_adoption.adopted_rule_ids[%d]" % i, rid))
    for i, act in enumerate(judgment.actions):
        if act.kb_ref_id:
            refs.append(("actions[%d].kb_ref_id" % i, act.kb_ref_id))

    for fld, ref_id in refs:
        group = None
        if fld.startswith("kb_adoption"):
            group = "rules" if "adopted_rule_ids" in fld else "precedents"
        entry, hit = kb_policy.resolve_reference(ref_id, ledger, cat, group)
        if entry is None and hit is None:
            violations.append(GateViolation(
                fld, "gate5.fake_kb_ref",
                "知识库引用编号 %s 在本地知识库与本次检索命中中均不存在,禁止编造引用" % ref_id,
            ))


# ---------------------------------------------------------------- 统一入口

def validate(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    *,
    env_profile: Any = None,
    kb_dir: Optional[pathlib.Path] = None,
    catalog: Optional[kbcatalog.Catalog] = None,
    today: str = "",
) -> GateResult:
    """逐项审计传入的判断。交付写作素材时由 prepare_submission 修正文字并处理硬伤。"""
    cat = _resolve_catalog(catalog, kb_dir)
    env_ver = _extract_env_version(env_profile)
    day = _today_str(today)
    violations: List[GateViolation] = []

    _check_gate1_single_root(ledger, judgment, violations)
    _check_gate2_confirm_four(ledger, judgment, violations)
    _check_gate3_actions_and_guc(ledger, judgment, cat, env_ver, day, violations)
    violations.extend(GateViolation(*v) for v in kb_policy.adoption_errors(ledger, judgment, cat, env_ver, day))
    # 已知缺陷归因(v1.7.3):登记且命中、版本在受影响范围、鉴别条件逐条有实测,才放「确认是已知缺陷」
    violations.extend(GateViolation(*v) for v in defect_claim.gate_errors(ledger, judgment, cat, env_profile=env_profile,
                                                                          env_version=env_ver))
    violations.extend(GateViolation(*v) for v in grounding.prose_errors(judgment, ledger))
    violations.extend(GateViolation(*v) for v in grounding.claim_errors(judgment, ledger, cat))
    roots = judgment.confirmed_root_causes()
    if judgment.root_cause is not None and judgment.root_causes:
        legacy, first = judgment.root_cause, judgment.root_causes[0]
        if replace(legacy, id=legacy.id or "RC1") != replace(first, id=first.id or "RC1"):
            violations.append(GateViolation("root_cause", "gate1.conflicting_roots", "新旧字段对同一根因的描述冲突"))
    if len({r.id for r in roots}) != len(roots):
        violations.append(GateViolation("root_causes", "gate2.duplicate_id", "根因编号必须唯一"))
    if len(ledger.by_id()) != len(ledger.items):
        violations.append(GateViolation("ledger.items", "gate2.duplicate_id", "台账证据编号为空或重复"))
    if judgment.health_issues and judgment.status != "issues_found":
        violations.append(GateViolation("health_issues", "gate1.issue_status", "当前状态不能附带巡检异常"))
    if judgment.status not in ROOTED_STATUSES and roots:
        violations.append(GateViolation("root_causes", "gate1.status", "该结论状态不能同时提交已确证根因"))
    for ex in judgment.investigation_trace.excluded:
        if ex.evidence_id and ex.evidence_id not in ledger.by_id():
            violations.append(GateViolation("investigation_trace.excluded", "gate5.fake_evidence", "排除依据不存在"))
    _check_gate5_ref_authenticity(ledger, judgment, cat, violations)
    # 白名单申请编号(v1.7.1):判断里写到的 P-… 必须是本问题台账里经 propose 登记过的
    violations.extend(GateViolation(*v) for v in wl_proposals.gate_errors(ledger, judgment))
    # 巡检异常的高风险处置(删除复制槽等)要带人工确认的前置条件并写明需人工执行(v1.7.0)
    violations.extend(GateViolation(*v) for v in health_disposal.gate_errors(ledger, judgment))
    # 对根因对象的人工平台操作(改回备份窗口、开启流控等)缺条件时明确退回(v1.7.0)
    violations.extend(GateViolation(*v) for v in platform_action.gate_errors(ledger, judgment))
    if ledger.is_inspect:   # 巡检档追加检查(v1.7.0);诊断台账不带巡检标记,不经过这里
        from . import inspect_gate
        violations.extend(GateViolation(*v) for v in inspect_gate.errors(ledger, judgment))

    ok = len(violations) == 0
    must_degrade = (not ok) and (ledger.retry_count >= MAX_RETRIES)
    return GateResult(
        ok=ok,
        violations=tuple(violations),
        retry_count=ledger.retry_count,
        must_degrade=must_degrade,
    )
