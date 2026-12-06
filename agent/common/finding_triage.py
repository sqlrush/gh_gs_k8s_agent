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
_SLOWSQL_CODES = frozenset({"SLOWSQL", "SLOWSQL_RUNNING", "SLOW_SQL", "TOPSQL_SLOW"})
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
