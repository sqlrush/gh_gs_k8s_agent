"""统一发现三档分级与已知误报降噪引擎 —— 纯函数,归属 COMMON["diag"]。

将健康检查 / 膨胀 / 慢 SQL / 参数审计产出的原始 Finding 严格分为四桶:
  1. actionable: 真正需要处理的问题(进入巡检正文);
  2. observation: 观察项(最多展示 5 条,一行一条,不进 P0/P1);
  3. env_fact: 正常环境事实(单机、未开归档、无效复制槽等,不进告警);
  4. exempted: 命中 D8 双层豁免清单(移出问题列表,保留记录供台账核对)。

内置已知误报修正:
  - 小表死元组(<50 MB 且无 xmin 阻塞且未禁用 autovacuum)→ 观察项;
  - 运维 DDL / COPY / VACUUM / ANALYZE / 临时表 / 审计查询 → 剥离出业务慢 SQL 问题;
  - 无效复制槽(restart_lsn=0/0 等)与单机/归档环境事实 → env_fact。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .memory.exemptions import Exemption, filter_exempted

SMALL_TABLE_THRESHOLD_BYTES = 50 * 1024 * 1024
MAX_OBSERVATIONS_SHOWN = 5

BUCKET_ACTIONABLE = "actionable"
BUCKET_OBSERVATION = "observation"
BUCKET_ENV_FACT = "env_fact"
BUCKET_EXEMPTED = "exempted"

_VACUUM_NOISE_CODES = frozenset({"VACUUM_OVERDUE", "VACUUM_DEAD_RATIO", "BLOAT_DEAD_TUPLES"})
# 健康检查实际产出的慢 SQL 代码是 SLOWSQL_TOP / SLOWSQL_RUNNING / SLOWSQL_LOW_CPU(v1.7.0 接入巡检时补齐前后两个)
_SLOWSQL_CODES = frozenset({"SLOWSQL", "SLOWSQL_TOP", "SLOWSQL_RUNNING", "SLOWSQL_LOW_CPU", "SLOW_SQL", "TOPSQL_SLOW"})
_MAINT_SQL_RE = re.compile(
    r"\b(?:CREATE\s+(?:UNIQUE\s+)?INDEX|VACUUM|ANALYZE|COPY\s+\S+|REINDEX|CLUSTER|ALTER\s+TABLE)\b"
    r"|pg_temp_\d+|审计日志|audit_log|pg_query_audit",
    re.I,
)
_ENV_FACT_RE = re.compile(
    r"保留位置无效|不保留\s*WAL|单机部署|无备库|未开启归档|未开归档|restart_lsn\s*=\s*0/0",
    re.I,
)


@dataclass(frozen=True)
class ClassifiedFinding:
    finding: Any
    bucket: str
    note: str = ""
    exemption: Optional[Exemption] = None


@dataclass(frozen=True)
class TriagedFindings:
    actionable: Tuple[ClassifiedFinding, ...] = ()
    observations: Tuple[ClassifiedFinding, ...] = ()
    env_facts: Tuple[ClassifiedFinding, ...] = ()
    exempted: Tuple[ClassifiedFinding, ...] = ()

    def visible_observations(self, limit: int = MAX_OBSERVATIONS_SHOWN) -> Tuple[ClassifiedFinding, ...]:
        return self.observations[:max(0, int(limit))]


def _get(item: Any, *keys: str, default: Any = "") -> Any:
    if isinstance(item, Mapping):
        for k in keys:
            if k in item and item[k] is not None:
                return item[k]
        return default
    for k in keys:
        val = getattr(item, k, None)
        if val is not None:
            return val
    return default


def _extract_table_bytes(finding: Any, explicit_bytes: Optional[int]) -> Optional[int]:
    if explicit_bytes is not None:
        return int(explicit_bytes)
    raw = _get(finding, "table_bytes", "total_bytes", default=None)
    if raw is not None and str(raw).strip() != "":
        try:
            return int(float(str(raw)))
        except (TypeError, ValueError):
            pass
    ev = str(_get(finding, "evidence", "summary", default=""))
    m = re.search(r"表大小\s*([0-9]+(?:\.[0-9]+)?)\s*MB", ev, re.I)
    if m:
        return int(float(m.group(1)) * 1024 * 1024)
    return None


def classify_finding(
    finding: Any,
    *,
    env_profile: Any = None,
    exemptions: Sequence[Exemption] = (),
    kb_rules: Sequence[Mapping[str, Any]] = (),
    table_bytes: Optional[int] = None,
    xmin_blocked: bool = False,
) -> ClassifiedFinding:
    """对单条 Finding 按「豁免 → 环境事实 → 已知误报降噪 → 环境预期 → 需处理问题」顺序分级。"""
    active, skipped = filter_exempted([finding], exemptions)
    if skipped and not active:
        ex = skipped[0][1]
        return ClassifiedFinding(
            finding=finding,
            bucket=BUCKET_EXEMPTED,
            note="命中%s豁免(%s:%s)" % ("共享" if ex.source == "shared" else "本地", ex.code, ex.reason or "已审批"),
            exemption=ex,
        )

    code = str(_get(finding, "code", "exemption_code", default="")).strip().upper()
    evidence = str(_get(finding, "evidence", "summary", "text", default=""))
    metric = str(_get(finding, "metric", "title", default=""))
    combined = "%s %s" % (metric, evidence)

    # 1. 正常环境事实不进告警
    if _ENV_FACT_RE.search(combined):
        return ClassifiedFinding(finding=finding, bucket=BUCKET_ENV_FACT, note="正常环境事实，不作为异常告警")

    # 2. 运维 DDL / COPY / 审计查询 / 临时表从业务慢 SQL 剥离
    if code in _SLOWSQL_CODES and _MAINT_SQL_RE.search(combined):
        return ClassifiedFinding(
            finding=finding,
            bucket=BUCKET_OBSERVATION,
            note="属运维 DDL / COPY / 临时表或审计查询，剥离出业务慢 SQL 问题，仅留作观察项",
        )

    # 3. 小表死元组降噪(<50 MB 且无 xmin 阻塞且非 autovacuum_enabled=false)
    if code in _VACUUM_NOISE_CODES and not xmin_blocked:
        tbytes = _extract_table_bytes(finding, table_bytes)
        if tbytes is not None and 0 < tbytes < SMALL_TABLE_THRESHOLD_BYTES:
            return ClassifiedFinding(
                finding=finding,
                bucket=BUCKET_OBSERVATION,
                note="表体积 %.1f MB（<50 MB）且未受 xmin 阻塞，暂列观察项，持续增长再处理"
                % (tbytes / (1024 * 1024)),
            )

    # 4. 本地知识库规范强制升级提示(不改变结构,仅附注依据)
    rule_note = ""
    for r in kb_rules:
        rid = str(r.get("id") or "").strip()
        rtext = str(r.get("rule") or r.get("title") or "")
        if rid and code and (code.lower() in rtext.lower() or (metric and metric.lower() in rtext.lower())):
            rule_note = "命中本地规范 %s" % rid
            break

    # 5. 环境档案预期提示(若表在期望触发线内且仅 NOTICE)
    sev_str = str(_get(finding, "severity", default="")).upper()
    if env_profile is not None and "NOTICE" in sev_str and not rule_note:
        return ClassifiedFinding(finding=finding, bucket=BUCKET_OBSERVATION, note="低级别关注项，归入观察项")

    return ClassifiedFinding(finding=finding, bucket=BUCKET_ACTIONABLE, note=rule_note)


def classify_findings(
    findings: Sequence[Any],
    *,
    env_profile: Any = None,
    exemptions: Sequence[Exemption] = (),
    kb_rules: Sequence[Mapping[str, Any]] = (),
) -> TriagedFindings:
    """批量将 findings 分入 actionable / observations / env_facts / exempted 四桶。"""
    act: List[ClassifiedFinding] = []
    obs: List[ClassifiedFinding] = []
    env_f: List[ClassifiedFinding] = []
    exm: List[ClassifiedFinding] = []

    for f in findings:
        cf = classify_finding(f, env_profile=env_profile, exemptions=exemptions, kb_rules=kb_rules)
        if cf.bucket == BUCKET_ACTIONABLE:
            act.append(cf)
        elif cf.bucket == BUCKET_OBSERVATION:
            obs.append(cf)
        elif cf.bucket == BUCKET_ENV_FACT:
            env_f.append(cf)
        else:
            exm.append(cf)
    return TriagedFindings(
        actionable=tuple(act),
        observations=tuple(obs),
        env_facts=tuple(env_f),
        exempted=tuple(exm),
    )


# ---------------------------------------------------------------- 巡检分级入口(v1.7.0,设计 §3.7 #2、#11)
#
# 为什么在这里:巡检正文的 P 级由脚本按规则定(写作时不下调、不补报),四桶分级正是「哪些算问题」的规则。
# 巡检编排读 grade_for_inspection 的结果定每条健康发现的 P 级上限;非巡检(runtime)不调这一段,行为不变。
#   · 需处理(actionable):按脚本判定的严重度定级,上限 P0;
#   · 观察项(observation):最多 P2 —— 不进 P0/P1;
#   · 正常环境事实、豁免项:不定级(none),只在正文的环境说明 / 豁免台账里出现;
#   · 「长期如此」:同一代码在最近若干次巡检的基线快照里每次都是需处理,说明不是这次才出现的异常,
#     归观察项(设计 §3.7 #2「超阈值且偏离同期基线才进 P0/P1;长期如此的归观察项」)。

P0, P1, P2, P_NONE = "P0", "P1", "P2", "none"
_P_ORDER = (P0, P1, P2, P_NONE)
INSPECTION_CEILING = {BUCKET_ACTIONABLE: P0, BUCKET_OBSERVATION: P2, BUCKET_ENV_FACT: P_NONE,
                      BUCKET_EXEMPTED: P_NONE}
# 脚本判定的严重度(common.finding.Severity 的整数值)→ P 级:严重 P0、告警 P1、关注 P2、健康不定级
_SEVERITY_P = {3: P0, 2: P1, 1: P2, 0: P_NONE}
_SEVERITY_NAMES = {"CRITICAL": 3, "WARN": 2, "WARNING": 2, "NOTICE": 1, "OK": 0}
# 基线快照里记需处理发现代码的键;连续出现这么多次算「长期如此」
BASELINE_CODES_KEY = "actionable_codes"
PERSISTENT_MIN_RUNS = 3


@dataclass(frozen=True)
class InspectionGrade:
    code: str
    bucket: str
    level: str          # 已按桶封顶后的 P 级(P0/P1/P2/none)
    ceiling: str        # 这个桶允许的最高级
    note: str
    finding: Any = None

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "bucket": self.bucket, "level": self.level, "ceiling": self.ceiling,
                "note": self.note}


def severity_level(finding: Any) -> str:
    """脚本判定的严重度 → P 级。认不出的严重度按「关注」(P2)算:不能因为认不出就升级或丢掉。"""
    raw = _get(finding, "severity", default=1)
    try:
        sev = int(raw)
    except (TypeError, ValueError):
        sev = _SEVERITY_NAMES.get(str(raw).strip().upper().split(".")[-1], 1)
    return _SEVERITY_P.get(max(0, min(3, sev)), P2)


def cap_level(level: str, ceiling: str) -> str:
    """取两者中较轻的一级(P 级数字越大越轻,none 最轻)。"""
    for name in (level, ceiling):
        if name not in _P_ORDER:
            raise ValueError("P 级须为 %s 之一,收到 %r" % ("/".join(_P_ORDER), name))
    return max(level, ceiling, key=_P_ORDER.index)


def grade_for_inspection(
    findings: Sequence[Any],
    *,
    env_profile: Any = None,
    exemptions: Sequence[Exemption] = (),
    kb_rules: Sequence[Mapping[str, Any]] = (),
    persistent_codes: Sequence[str] = (),
) -> Tuple[InspectionGrade, ...]:
    """巡检健康发现的分级入口:四桶分级 + 长期如此降为观察项 + 按桶封顶的 P 级。"""
    persistent = frozenset(str(c).strip().upper() for c in persistent_codes)
    out = []
    for f in findings or ():
        cf = classify_finding(f, env_profile=env_profile, exemptions=exemptions, kb_rules=kb_rules)
        code = str(_get(f, "code", "exemption_code", default="")).strip().upper()
        bucket, note = cf.bucket, cf.note
        if bucket == BUCKET_ACTIONABLE and code in persistent:
            bucket = BUCKET_OBSERVATION
            note = "最近 %d 次以上巡检每次都有,长期如此,归观察项(不进 P0/P1)" % PERSISTENT_MIN_RUNS
        ceiling = INSPECTION_CEILING[bucket]
        out.append(InspectionGrade(code, bucket, cap_level(severity_level(f), ceiling), ceiling, note, f))
    return tuple(out)


def grading_dict(grades: Sequence[InspectionGrade]) -> Dict[str, Any]:
    """给健康检查 JSON(--grade)与巡检台账用:每条的桶与 P 级,以及最高一级。"""
    levels = [g.level for g in grades]
    top = min(levels, key=_P_ORDER.index) if levels else P_NONE
    return {"top_level": top, "items": [g.to_dict() for g in grades]}


def baseline_metrics(grades: Sequence[InspectionGrade]) -> Dict[str, Any]:
    """这次巡检要记进实例基线快照(memory.record_baseline_snapshot)的内容:需处理发现的代码。"""
    codes = sorted({g.code for g in grades if g.bucket == BUCKET_ACTIONABLE and g.code})
    return {BASELINE_CODES_KEY: codes}


def persistent_codes_from(snapshots: Sequence[Any], min_runs: int = PERSISTENT_MIN_RUNS) -> Tuple[str, ...]:
    """最近 min_runs 次基线快照里每次都是需处理的发现代码(快照按新到旧排,memory.load_memory 的顺序)。
    快照不足 min_runs 次时一个都不算 —— 没有足够的历史就不能说「长期如此」。"""
    recent = list(snapshots or ())[:max(1, int(min_runs))]
    if len(recent) < max(1, int(min_runs)):
        return ()
    sets = [frozenset(str(c).upper() for c in (_get(_get(s, "metrics", default={}), BASELINE_CODES_KEY,
                                                     default=()) or ())) for s in recent]
    return tuple(sorted(frozenset.intersection(*sets)))
