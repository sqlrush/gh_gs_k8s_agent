"""健康问题的脚本分级(设计 §3.7 第 1、2 条):把结论里的健康问题交给 finding_triage.grade_for_inspection。

**为什么不直接用模型写的 P 级。** 健康检查的发现要先分四桶(需处理 / 观察项 / 环境事实 / 已豁免)并按桶封顶,
最近几次巡检每次都有的需处理发现算「长期如此」降为观察项 —— 这些规则在 finding_triage 里,巡检与健康检查
(--grade)共用一份。这里只做两件事:把 HealthIssue 转成分级入口认的发现字段;读写「长期如此」要用的历史快照。

发现代码:模型写在 exemption_code 里的优先;没写就从它引用的健康检查条目摘要里认(skillrecord 写成「发现 CODE」)。
"""
from __future__ import annotations

import re
import sys
from typing import Any, Dict, Mapping, Sequence, Tuple

from .. import finding_triage as ft

# HealthIssue 的 P 级 → common.finding.Severity 的整数(严重 3 / 告警 2 / 关注 1);分级入口按它和桶封顶
CLAIM_SEVERITY = {"P0": 3, "P1": 2, "P2": 1}
ACTIONABLE = ft.BUCKET_ACTIONABLE
BASELINE_CODES_KEY = ft.BASELINE_CODES_KEY
_FINDING_CODE = re.compile(r"发现 ([A-Z][A-Z0-9_]+)")
# 写作提示:脚本分级后不按问题写的桶。环境事实 / 已豁免正文不报成问题,观察项一句带过
QUIET_BUCKETS = (ft.BUCKET_ENV_FACT, ft.BUCKET_EXEMPTED)
OBSERVATION = ft.BUCKET_OBSERVATION
QUIET_LINE = "脚本判为环境事实或已豁免，正文不报成问题、不提豁免：%s"
OBSERVATION_LINE = "脚本判为观察项（可留意、不用处理，正文一句带过）：%s"


def issue_code(issue: Any, by_id: Mapping[str, Any]) -> str:
    code = str(getattr(issue, "exemption_code", "") or "").strip().upper()
    if code:
        return code
    for eid in getattr(issue, "evidence_ids", ()) or ():
        m = _FINDING_CODE.search(str(getattr(by_id.get(eid), "summary", "") or ""))
        if m:
            return m.group(1)
    return ""


def as_finding(issue: Any, code: str) -> Dict[str, Any]:
    """分级入口按 code / severity / metric / evidence 认发现:标题当指标名,影响与处置当依据(认环境事实用)。"""
    return {"code": code, "severity": CLAIM_SEVERITY.get(str(issue.severity).upper(), 1), "metric": issue.title,
            "evidence": "%s %s" % (issue.impact, issue.action)}


def grades(judgment: Any, ledger: Any, *, env_profile: Any = None,
           persistent_codes: Sequence[str] = ()) -> Tuple[ft.InspectionGrade, ...]:
    by_id = ledger.by_id()
    findings = [as_finding(i, issue_code(i, by_id)) for i in getattr(judgment, "health_issues", ()) or ()]
    return ft.grade_for_inspection(findings, env_profile=env_profile, persistent_codes=persistent_codes)


def cap(level: str, ceiling: str) -> str:
    return ft.cap_level(level, ceiling)


def persistent_codes(instance_key: str) -> Tuple[str, ...]:
    """最近几次巡检每次都是需处理的发现代码(读实例记忆里的基线快照)。读不到就当没有历史,不说「长期如此」。"""
    try:
        from ..memory.store import load_memory
        return ft.persistent_codes_from(load_memory(instance_key).baseline_snapshots)
    except (OSError, ValueError) as exc:
        print("warn: 历史基线快照没读到（%s），本次不判「长期如此」" % exc, file=sys.stderr)
        return ()


def env_profile_of(instance_key: str) -> Any:
    """环境档案(分级入口认「环境预期」用,如单机没有备库);读不到为 None,分级照常。"""
    try:
        from ..env_profile import store as ep_store
        return ep_store.load_profile(instance_key)
    except (OSError, ValueError) as exc:
        print("warn: 环境档案没读到（%s），健康分级不看环境预期" % exc, file=sys.stderr)
        return None



def writing_lines(graded: Sequence[Any]) -> Tuple[str, ...]:
    """巡检状态里给写作的分桶提示(模型写的 health_issues 里有被脚本判成不算问题的项时才有)。"""
    def titles(buckets: Sequence[str]) -> str:
        return "；".join(g.title for g in graded if getattr(g, "bucket", "") in buckets)
    quiet, observed = titles(QUIET_BUCKETS), titles((OBSERVATION,))
    return tuple(line % names for line, names in ((QUIET_LINE, quiet), (OBSERVATION_LINE, observed)) if names)
