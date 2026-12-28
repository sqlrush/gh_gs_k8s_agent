"""收口前按台账里现成的确证组合补齐确证条件(v1.7.7 P3)。

**为什么。** 见过这样的提交:根因引了分项悬殊的那条累计读数(confl_snapshot=412),台账里也有统计重置时刻,
proof_combo.ready_proof 能给出核对过的组合;模型却没写全 confirm_check(或写在根因顶层),修正机会用完后按潜在根因收口。
收口前先试一次:已确证的根因引了组合里的读数、确证条件有空缺时,空缺的那几项照组合补上,再完整过一遍证据门;
过不了照旧按潜在根因收口。只补空缺项,不改模型写了的编号;没有引用那条读数的根因不动。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Optional, Tuple

from .proof_combo import ready_proof

KEYS = ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")
REASON = "确证条件有空缺，按台账里现成的确证组合补齐后重新核对"


def _filled(rc: Any, proof: Any) -> Optional[Any]:
    cited = set(rc.evidence_ids) | set(rc.confirm_check.all_ids())
    if not set(proof.evidence_ids) <= cited:
        return None
    blanks = [k for k in KEYS if not getattr(rc.confirm_check, k)]
    if not blanks:
        return None
    check = replace(rc.confirm_check, **{k: getattr(proof.check, k) for k in blanks})
    return replace(rc, confirm_check=check, primary_object=rc.primary_object or proof.primary_object)


def fill(judgment: Any, ledger: Any) -> Optional[Tuple[Any, Tuple[str, ...]]]:
    """(补好的判断, 补进去的编号);已确证判断里没有可补的根因、台账里没有现成组合时 None。"""
    if getattr(judgment, "status", "") != "confirmed":
        return None
    proof = ready_proof(ledger)
    if proof is None:
        return None
    single = not judgment.root_causes and judgment.root_cause is not None     # 旧格式的单个 root_cause
    source = (judgment.root_cause,) if single else tuple(judgment.root_causes)
    roots = tuple(_filled(rc, proof) or rc for rc in source)
    if roots == source:
        return None
    ids = tuple(dict.fromkeys(i for k in KEYS for i in getattr(proof.check, k)))
    filled = replace(judgment, root_cause=roots[0]) if single else replace(judgment, root_causes=roots, root_cause=None)
    return filled, ids
