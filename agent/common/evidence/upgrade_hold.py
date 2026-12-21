"""潜在根因放行前的一次升级提示(v1.7.3 rc8)。

证据门按潜在根因放行了,但台账里已经有按证据门核对过的现成确证组合(proof_combo.ready_proof:分项读数配统计重置、
上限用满、事务内空闲的会话归并),且这份潜在根因引了组合里的读数或点了它的对象:先不出素材,退回一次并附上照填的
组合(proof_hint_lines),提示可以按已确证提交。不计修正次数;每份台账只提示一次(台账记 upgrade_held);
「实例」「数据库」这类泛称对象不算点到组合的对象,只认编号交集(多拦一次要多花 5–10 秒,还可能把无关现象诱导成「确认是」);
巡检档、已提示过的不拦;离截止不够再交一次时由调用方不调这里。仍按潜在根因原样再交,照常出素材。
"""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Any

from . import grounding, proof_combo

logger = logging.getLogger(__name__)

UPGRADE_TITLE = "证据门已按潜在根因核对通过，但台账里已有能确证的现成组合（这次不出素材、不计修正次数）："
UPGRADE_RULE = "照这个组合改交 status=confirmed 即可；确认它说的不是用户问的现象时，按潜在根因原样再交一次就出素材。"
# 泛指整个实例 / 数据库的对象名(比较前去空白、转小写):只认编号交集
_GENERIC_OBJECTS = frozenset({"实例", "整个实例", "该实例", "本实例", "数据库", "整个数据库", "该数据库", "本数据库",
                              "全库", "整库", "instance", "database"})


def _generic(name: Any) -> bool:
    return re.sub(r"\s+", "", str(name or "")).lower() in _GENERIC_OBJECTS


def _names_combo(proof: Any, rc: Any) -> bool:
    """根因的主要对象点到了组合的对象;任一边是泛称时不算。"""
    if _generic(proof.primary_object) or _generic(rc.primary_object):
        return False
    return grounding.names_object(proof.primary_object, rc.primary_object or "")


def _related(proof: Any, judgment: Any) -> bool:
    """潜在根因引了组合里的读数,或主要对象点到了组合的(非泛称)对象。"""
    ids = set(proof.evidence_ids) | set(proof.check.all_ids())
    return any(ids & set(rc.evidence_ids) or _names_combo(proof, rc) for rc in judgment.confirmed_root_causes())


def hold(ledger_ref: str, ledger: Any, judgment: Any) -> str:
    """要拦时记下「已提示升级」并返回说明;不拦返回空串。记不进台账时不拦(否则每次重交都会被拦)。"""
    if judgment.status != "potential" or ledger.is_inspect or getattr(ledger, "upgrade_held", False):
        return ""
    proof = proof_combo.ready_proof(ledger)
    if proof is None or not _related(proof, judgment):
        return ""
    from .ledger import update_ledger
    try:
        update_ledger(ledger_ref, ledger, lambda cur: replace(cur, upgrade_held=True))
    except (OSError, ValueError) as exc:
        logger.warning("记「已提示升级」失败,本次不拦: %s", exc)
        return ""
    return "\n".join([UPGRADE_TITLE, *proof_combo.proof_hint_lines(proof), UPGRADE_RULE]) + "\n"
