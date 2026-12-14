"""巡检判级(设计 §3.7 第 1、2 条):级别由脚本按规则定,写作时不下调、不补报。

规则:
  1. 先取「申报级别」:健康问题用它的 P0/P1/P2;已确证 / 潜在根因用挂在它上面的处置优先级(INFO 记 P2),
     没有处置的记 P2;证据不足(inconclusive)记 P2;健康 / 数据库侧正常不出问题项。
  2. 申报 P0/P1 的要有依据才保留(LEVEL_TABLE,修改说明 2.8;justification),三类之一:
       · 此刻正在发生的急性实测:引用的实测来自锁链、事务内空闲的根会话、过了告警档的内存挤占(ACUTE_SOURCES);
       · 告警核实属实(verdict=confirmed);
       · 正在恶化、有实测为证的风险(worsening.py:复制槽积压在涨、归档在失败、同步备缺失且写事务确实在等同步;
         认法只看发现代码 + 数值或趋势,不看标题)。
     都没有时一律封顶为 P2(按需处理),巡检状态里写明封顶原因(cap_lines)。单纯「数值偏离同期基线」或拐点定位
     找到了起点不再单独算依据:没有告警、没有此刻正在发生的影响时,一条语句变慢了几倍也是按需处理的 P2
     (变更后巡检里回退参数这类处置,模型常把优先级填成 P1)。平台快照(告警条数、空间水位、平台巡检)同样不算。
  3. 告警核实为「已恢复 / 未复现 / 指标不符」时,问题此刻不在或说法不实,一律不高于 P2。
  4. 健康世界(status=healthy)永远不出 P0/P1(status.InspectStatus 也会拒绝)。
  5. 健康问题另外过一遍脚本分级(health_grade → finding_triage.grade_for_inspection):按桶封顶,
     环境事实 / 已豁免不算问题项,最近几次巡检每次都有的算「长期如此」(不偏离),两者取较轻的一级;
     健康问题全被分成不算问题项时,总体按健康收口。

脚本发现(common/finding.Severity)按同一张表折算:CRITICAL 视同申报 P0、WARN 视同 P1、
NOTICE / OK 只是观察或正常,不成问题项。问题项引用了「严重」级的脚本发现(worsening.claim_of,如同步提交无同步备)时,
申报级别取它与模型申报的较高者 —— 模型漏写处置优先级、或写低了,不让一个写事务全部挂住的问题定成 P2。
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple

from . import attention, health_grade, worsening
from .facts import SLOT_TIME
from .slots import INSPECT_CATEGORY

P0, P1, P2, NONE = "P0", "P1", "P2", "none"
ORDER = (P0, P1, P2, NONE)
DEVIATION_RATIO = 0.5          # 偏离基线 50% 以上算显著偏离
LEVEL_TABLE = {(P0, True): P0, (P0, False): P2, (P1, True): P1, (P1, False): P2, (P2, True): P2, (P2, False): P2}
FINDING_CLAIM = {"CRITICAL": P0, "WARN": P1}
SETTLED_VERDICTS = ("recovered", "not_reproduced", "metric_mismatch")
# 此刻正在发生的:锁链、事务内空闲的根会话,以及过了告警档的内存挤占(首诊只在动态内存使用率到 80% 告警档、
# 又有仍在执行的长语句所在会话占着大内存时才记 triage.running_mem —— 别的会话此刻就申请不到内存)
ACUTE_SOURCES = ("triage.lock_chain", "confirm.root_clues", "confirm.xact_rollback_risk", "triage.running_mem")
ISSUE_STATUSES = ("confirmed", "potential", "issues_found", "inconclusive")


CAP_NOTE = "「%s」报的是 %s，但这次没有告警属实、没有此刻正在发生的影响、也没有在恶化的风险，按需处理，定为 P2"


@dataclasses.dataclass(frozen=True)
class Graded:
    title: str
    claimed: str
    level: str
    deviates: bool                      # 有 P0/P1 的依据(justification 非空;字段名沿用旧称)
    evidence_ids: Tuple[str, ...] = ()
    code: str = ""                      # 健康问题对应的发现代码(脚本分级用)
    bucket: str = ""                    # 脚本分级的桶:actionable / observation / env_fact / exempted
    basis: str = ""                     # P0/P1 的依据(一句话);封顶时为空
    capped: bool = False                # 申报 P0/P1 因没有依据被封顶为 P2

    def to_dict(self) -> dict:
        return {"title": self.title, "claimed": self.claimed, "level": self.level, "deviates": self.deviates,
                "evidence_ids": list(self.evidence_ids), "code": self.code, "bucket": self.bucket,
                "basis": self.basis, "capped": self.capped}


def top(levels: Iterable[str]) -> str:
    found = [lv for lv in levels if lv in ORDER]
    return min(found, key=ORDER.index) if found else NONE


def grade(claimed: str, deviates: bool, verdict: str = "n/a") -> str:
    level = LEVEL_TABLE.get((claimed if claimed in (P0, P1, P2) else P2, bool(deviates)), P2)
    return P2 if verdict in SETTLED_VERDICTS and level in (P0, P1) else level


def finding_level(severity: Any, deviates: bool, verdict: str = "n/a") -> str:
    """脚本发现的级别 → 巡检级别。CRITICAL/WARN 按表折算,其余(NOTICE/OK)不成问题项。"""
    name = str(getattr(severity, "name", severity) or "").upper()
    claim = FINDING_CLAIM.get(name)
    return grade(claim, deviates, verdict) if claim else NONE


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def item_deviates(item: Any) -> bool:
    if getattr(item, "kind", "") != "measured" or not getattr(item, "confirmed", False):
        return False
    if getattr(item, "source", "") in ACUTE_SOURCES:
        return True
    if getattr(item, "category", "") == INSPECT_CATEGORY and getattr(item, "metric", "") == SLOT_TIME:
        return True                     # 编排记的时间槽事实只来自拐点定位与告警核实:有明确的发作时刻
    value, base = _number(getattr(item, "value", None)), _number(getattr(item, "baseline", None))
    if value is None or base is None:
        return False
    return abs(value - base) >= DEVIATION_RATIO * max(abs(base), 1e-9)


def _acute(item: Any) -> bool:
    return (getattr(item, "kind", "") == "measured" and bool(getattr(item, "confirmed", False))
            and getattr(item, "source", "") in ACUTE_SOURCES)


def justification(ids: Sequence[str], by_id: Mapping[str, Any], verdict: str = "n/a") -> str:
    """P0/P1 的依据(一句话):引用了此刻正在发生的急性实测、告警核实属实、或引用的实测是正在恶化的风险;都没有为空串。"""
    acute = [i for i in ids if i in by_id and _acute(by_id[i])]
    if acute:
        return "此刻正在发生（%s）" % "、".join(dict.fromkeys(acute))
    if verdict == "confirmed":
        return "告警核实属实"
    worse = worsening.reasons(ids, by_id)
    return "正在恶化（%s）" % "；".join(worse) if worse else ""


def _capped(claimed: str, basis: str, verdict: str) -> bool:
    return claimed in (P0, P1) and not basis and verdict not in SETTLED_VERDICTS


def cap_lines(items: Sequence[Graded]) -> Tuple[str, ...]:
    """巡检状态里写给写作的封顶原因(申报 P0/P1 没有依据、被定为 P2 的每一项一行)。"""
    return tuple(CAP_NOTE % (g.title or "结论", g.claimed) for g in items if g.capped)


def deviates(ids: Sequence[str], by_id: Mapping[str, Any], onset_found: bool = False) -> bool:
    """引用的证据里有没有「偏离同期基线」的(背景读数:修改说明 2.8 起不再单独作 P0/P1 的依据,定级看 justification);
    拐点定位找到了起点、引用的实测是正在恶化的风险也算。"""
    return (onset_found or any(item_deviates(by_id[i]) for i in ids if i in by_id)
            or bool(worsening.reasons(ids, by_id)))


def _action_claims(judgment: Any) -> Mapping[str, str]:
    """每个根因挂的处置里最高的优先级(INFO 记 P2)。"""
    out: dict = {}
    for act in getattr(judgment, "actions", ()) or ():
        level = act.priority if act.priority in (P0, P1, P2) else P2
        key = act.root_cause_id or ""
        out[key] = top((out.get(key, NONE), level))
    return out


def _root_items(judgment: Any) -> Iterable[Tuple[str, str, Tuple[str, ...]]]:
    """(标题, 根因编号, 证据编号) —— 已确证与潜在根因同一口径。"""
    for rc in judgment.confirmed_root_causes():
        # 标题被证据门的写作校正摘掉时(数字没出处等),按 attention.root_label 兜底(主对象、机制第一句……),
        # 巡检状态里封顶原因、待人工确认才说得清是哪一项
        yield attention.root_label(rc), rc.id, tuple(rc.evidence_ids)


# 引用了这些「此刻正在发生」的实测,申报至少这一级:过了告警档的内存挤占(别的会话此刻就申请不到内存)。
# 模型没写处置优先级、或处置被证据门摘掉时,不让它落到缺省的 P2
ACUTE_FLOORS = {"triage.running_mem": P1}


def _acute_floor(ids: Sequence[str], by_id: Mapping[str, Any]) -> str:
    return top(ACUTE_FLOORS[by_id[i].source] for i in ids
               if i in by_id and _acute(by_id[i]) and by_id[i].source in ACUTE_FLOORS)


def with_finding_claim(claimed: str, ids: Sequence[str], by_id: Mapping[str, Any]) -> str:
    """申报级别:模型申报的、所引脚本发现带来的(worsening.claim_of)与所引急性实测的下限(ACUTE_FLOORS)取最高者。"""
    return top((claimed if claimed in (P0, P1, P2) else P2, worsening.claim_of(ids, by_id) or NONE,
                _acute_floor(ids, by_id)))


def _raised(judgment: Any, by_id: Mapping[str, Any]) -> Any:
    """健康问题的申报级别按所引脚本发现抬高后的判断(脚本分级与判级都用它;不改原判断)。"""
    issues = [dataclasses.replace(i, severity=with_finding_claim(i.severity, tuple(i.evidence_ids), by_id))
              for i in getattr(judgment, "health_issues", ()) or ()]
    return SimpleNamespace(health_issues=issues)


def _health_items(judgment: Any, ledger: Any, verdict: str, onset_found: bool, *, env_profile: Any,
                  persistent_codes: Sequence[str]) -> Tuple[Graded, ...]:
    by_id = ledger.by_id()
    judgment = _raised(judgment, by_id)
    scripted = health_grade.grades(judgment, ledger, env_profile=env_profile, persistent_codes=persistent_codes)
    persistent = {str(c).upper() for c in persistent_codes}
    out = []
    for issue, g in zip(judgment.health_issues, scripted):
        basis = justification(tuple(issue.evidence_ids), by_id, verdict) if g.code not in persistent else ""
        level = health_grade.cap(grade(issue.severity, bool(basis), verdict), g.level)
        out.append(Graded(issue.title, issue.severity, level, bool(basis), tuple(issue.evidence_ids), g.code, g.bucket,
                          basis, _capped(issue.severity, basis, verdict) and level == P2))
    return tuple(out)


def graded_items(judgment: Any, ledger: Any, verdict: str = "n/a", onset_found: bool = False, *,
                 env_profile: Any = None, persistent_codes: Sequence[str] = ()) -> Tuple[Graded, ...]:
    status = getattr(judgment, "status", "")
    if status not in ISSUE_STATUSES:
        return ()
    by_id = ledger.by_id()
    if status == "issues_found":
        return _health_items(judgment, ledger, verdict, onset_found, env_profile=env_profile,
                             persistent_codes=persistent_codes)
    if status == "inconclusive":
        return (Graded("还不能确定根因", P2, P2, False),)
    claims = _action_claims(judgment)
    out = []
    for title, rc_id, ids in _root_items(judgment):
        act_ids = tuple(e for a in judgment.actions if a.root_cause_id in ("", rc_id) for e in a.evidence_ids)
        claim = with_finding_claim(claims.get(rc_id) or claims.get("") or P2, ids + act_ids, by_id)
        basis = justification(ids + act_ids, by_id, verdict)
        level = grade(claim, bool(basis), verdict)
        out.append(Graded(title, claim, level, bool(basis), ids, basis=basis, capped=_capped(claim, basis, verdict)))
    return tuple(out)


def overall_of(judgment: Any, items: Sequence[Graded]) -> Tuple[str, str]:
    """(status, top_severity):有问题项 → issues + 最高级别;健康 / 数据库侧正常,或健康问题全被脚本分级
    判成环境事实 / 已豁免 → healthy + none。"""
    status = getattr(judgment, "status", "")
    if status not in ISSUE_STATUSES:
        return "healthy", NONE
    levels = [g.level for g in items if g.level != NONE]
    if status == "issues_found" and items and not levels:
        return "healthy", NONE
    return "issues", top(levels) if levels else P2


def overall(judgment: Any, ledger: Any, verdict: str = "n/a", onset_found: bool = False, *,
            env_profile: Any = None, persistent_codes: Sequence[str] = ()) -> Tuple[str, str]:
    items = graded_items(judgment, ledger, verdict, onset_found, env_profile=env_profile,
                         persistent_codes=persistent_codes)
    return overall_of(judgment, items)
