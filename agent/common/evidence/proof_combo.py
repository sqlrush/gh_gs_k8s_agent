"""证据门退回提示里的现成确证组合与「还差哪一条」(v1.7.2 rc9;rc7 只有分项读数一种,原在 gate.py,gate 照旧导出)。

现成组合(ReadyProof):台账里按证据门核对过、照填就能确证的 primary_object、evidence_ids 与确证四条件,三种:
  · 分项读数:统计区间覆盖故障时期的分项悬殊读数,配统计重置时刻那条记录作时间吻合(grounding.breakdown_proof);
  · 上限用满:同一对象、同一口径的上限读数与此刻合计用量,合计不小于上限(saturation.pairs);
  · 事务中空闲按语句归并(v1.7.3):占大头、还在新开的那一类,会话数与近 10 分钟新开两条(triage/idle_txn.leads);
  · 持久状态(v1.7.7 B):当次实测取到的结构 / 配置状态就是现象的直接机制,这一条同时作四个条件(persistent_state)。
还差一条(ProofGap):有分项悬殊的读数、台账里却没有统计重置时刻那条;有上限读数、却没有同一对象的合计用量。
退回提示点名下一步(用哪个技能 / 哪个条目、按哪列分组、对哪列求和),条目号、列名、对象名都取自本次台账。
台账原文摘录先列组合 / 缺口用到的记录、再列白名单读数,免得关键读数排在后面被字数上限截掉。
只给提交判断的模型看,不进写作素材(写作素材里的缺口说明见 grounding._chain_missing)。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from ..triage import idle_txn
from . import grounding, persistent_state, readings, saturation
from .schema import ConfirmCheck, RootCause

KIND_BREAKDOWN = "breakdown"
KIND_SATURATION = "saturation"
KIND_IDLE_LEAD = "idle_lead"
KIND_PERSISTENT = "persistent"
_HINT_ERRORS = (AttributeError, KeyError, TypeError, ValueError, IndexError)   # 提示只是辅助:出错只记日志,退回本身不变
_LOG = logging.getLogger(__name__)

# 分项读数的现成组合(v1.7.2 rc7,与 rc8 逐字一致)
PROOF_HINT = ("台账里 [%s] 是同一行按原因分项的计数里远多于其余各项的那一项，统计区间（自 [%s] 记的统计重置起）覆盖了故障时期、"
              "其余各项少到解释不了用户说的现象。这条读数说的就是用户问的现象时，可以按已确证提交："
              "primary_object 写 %s，evidence_ids 含 %s，confirm_check 照这个组合填 %s；db_mechanism 只写实测到的分项原值，"
              "哪一次现象对应哪一次计数放进下一步，不必为它另提白名单申请。")
# 上限用满的现成组合(v1.7.2 rc9)
SATURATION_HINT = ("台账里 [%s] 是 %s 此刻的连接合计（%s = %s），[%s] 是同一对象、同一口径的连接上限（%s = %s）："
                   "合计已到上限，「用量 ≥ 上限」本身就把对象和用户说的现象连起来了（因果闭环），不需要再找拒绝连接的日志。"
                   "这正是用户问的现象时，可以按已确证提交：primary_object 写 %s，evidence_ids 含 %s，confirm_check 照这个组合填 %s；"
                   "db_mechanism 只写实测到的合计与上限原值。")
# 事务中空闲按语句归并里主次分明那一类的现成组合(v1.7.3)
IDLE_LEAD_HINT = ("台账里 [%s] 是事务中空闲会话按语句归并后会话数最多的一类（%s 个，占同一次归并到的 %s 个的 %s%%），"
                  "[%s] 是同一类近 10 分钟新开的个数（%s 个，其余各类没有它多）：这一类占大头、还在新开，本身就把对象和"
                  "「事务中空闲的会话越来越多、挂着不动」连起来了（因果闭环）。这正是用户问的现象时，可以按已确证提交："
                  "primary_object 写 %s，evidence_ids 含 %s，confirm_check 照这个组合填 %s；db_mechanism 只写这一类的实测原值，"
                  "其余各类照概况原值另写，不混进这一类。")
IDLE_LEAD_HEAD_HINT = ("台账里 [%s] 是事务中空闲会话按语句归并的概况：第一类 %s 个，占归并到的 %s 个的 %s%%，近 10 分钟还新开 %s 个，"
                       "其余各类没有它多 —— 这一类占大头、还在新开，本身就把对象和「事务中空闲的会话越来越多、挂着不动」连起来了"
                       "（因果闭环）。这正是用户问的现象时，可以按已确证提交：primary_object 写 %s，evidence_ids 含 %s，"
                       "confirm_check 照这个组合填 %s；db_mechanism 只写这一类的实测原值，其余各类照概况原值另写。")
# 持久状态的现成组合(v1.7.7 B)
PERSISTENT_HINT = ("台账里 [%s] 是当次实测取到的%s：它本身就是用户说的现象的直接机制，状态一直在、台账里没有记录表明它在现象出现之后"
                   "才形成，「状态持续存在」就承担时间吻合，这一条同时作存在性、量级与因果闭环。这正是用户问的现象时，可以按已确证提交："
                   "primary_object 写 %s，evidence_ids 含 %s，confirm_check 照这个组合填 %s；db_mechanism 只写实测到的状态原值，"
                   "这个状态从什么时候起形成、某一次事件对应哪一刻，放进下一步。")
# 还差一条(v1.7.2 rc9)
RESET_GAP_HINT = ("台账里 [%s] 是同一行按原因分项的计数里远多于其余各项的那一项，但台账里没有统计重置时刻那条记录，"
                  "说不清这些累计次数从哪天起算。下一步：用 `record … -- gaussdb-changes` 记一次变更概况（会记下统计重置时刻）再提交；"
                  "统计区间覆盖了故障时期时，退回提示会给出照填就能确证的组合。")
LIMIT_GAP_HEAD = "台账里 [%s] 是%s %s 的连接上限（%s = %s），还没有同一对象此刻的连接合计%s。"
LIMIT_GAP_PARTS = "（%s 按更细维度拆开，只是一部分，不能相加当合计）"
LIMIT_GAP_STEP = ("下一步：用条目 #%s，本地再加工按该对象求合计 —— `record … -- gaussdb-whitelist run --id %s`（参数照 [%s] 那次）"
                  "加 `--local-sql \"%s\"`，即按 %s 过滤并分组、%s。")
LIMIT_GAP_GENERIC = "下一步：取只按这个对象分组的一行合计（对象里只有这一列，连接数对该对象求和）。"
LIMIT_CLOSES = ("拿到同一对象的合计后，「用量 ≥ 上限」本身就是因果闭环，不需要再找拒绝连接的日志："
                "上限与合计两条一起放进 chain_closed_ids，合计那条同时作存在性、时间吻合与量级。")


@dataclass(frozen=True)
class ReadyProof:
    """按证据门核对过的现成组合;items 是组合用到的记录(摘录排在最前);lead 是按语句归并那一种的读数概要、
    持久状态那一种的状态类别(persistent_state.Kind),其余为 None。"""
    kind: str
    primary_object: str
    evidence_ids: Tuple[str, ...]
    check: ConfirmCheck
    items: Tuple[Any, ...]
    lead: Any = None


@dataclass(frozen=True)
class ProofGap:
    """还差一条才能确证:退回提示里点名下一步的几句,与摘录要排在最前的记录。"""
    lines: Tuple[str, ...]
    items: Tuple[Any, ...]


def find_breakdown(ledger) -> Optional[Tuple[Any, Any]]:
    """台账里能直接确证的分项读数,配统计重置时刻那条记录作时间吻合:(读数, 重置记录);没有时为 None。
    按这个组合核对过证据门才给(v1.7.2 rc7 起在 grounding.breakdown_proof,rc9 搬来,那个名字照旧能取)。"""
    _reset, reset_ids = readings.stats_reset(ledger.items)
    if not (grounding.SEPARATES_CLOSES_CHAIN and reset_ids):
        return None
    by_id = ledger.by_id()
    for item in ledger.items:
        if not item.objects or not grounding._covers(item, ledger):
            continue
        combo = _breakdown(item, by_id[reset_ids[0]])
        root = RootCause(title=str(item.metric), app_view="", db_mechanism="", primary_object=combo.primary_object,
                         evidence_ids=combo.evidence_ids, confirm_check=combo.check)
        if not any(True for _ in grounding.proof_errors(root, ledger)):
            return item, by_id[reset_ids[0]]
    return None


def breakdown_proof(ledger) -> Optional[Tuple[Any, Any]]:
    """find_breakdown 的退回提示版:核对出错时为 None(rc7 的接口,gate.breakdown_proof)。"""
    try:
        return find_breakdown(ledger)
    except _HINT_ERRORS:
        _LOG.debug("退回提示的现成确证组合核对失败", exc_info=True)
        return None


def ready_proof(ledger) -> Optional[ReadyProof]:
    """台账里的现成组合:先找分项读数,再找上限用满、事务中空闲的归并,最后找持久状态(按证据门核对过才给);
    都没有或核对出错时为 None。"""
    try:
        found = find_breakdown(ledger)
        if found:
            return _breakdown(*found)
        combos = (_saturation(usage, limit, ledger) for usage, limit in saturation.pairs(ledger.items))
        found = next((combo for combo in combos if combo), None)
        found = found or next((combo for combo in map(lambda lead: _idle_lead(lead, ledger), idle_txn.leads(ledger.items))
                               if combo), None)
        return found or next((combo for combo in (_persistent(item, ledger) for item in ledger.items) if combo), None)
    except _HINT_ERRORS:
        _LOG.debug("退回提示的现成确证组合核对失败", exc_info=True)
        return None


def _breakdown(reading, reset) -> ReadyProof:
    check = ConfirmCheck(exists_ids=(reading.id,), time_match_ids=(reset.id,), magnitude_ids=(reading.id,),
                         chain_closed_ids=(reading.id,))
    return ReadyProof(KIND_BREAKDOWN, reading.objects[0], (reading.id,), check, (reading, reset))


def _saturation(usage, limit, ledger) -> Optional[ReadyProof]:
    """合计那条作存在性、时间吻合与量级,上限与合计一起作因果闭环;按证据门核对过才给。"""
    check = ConfirmCheck(exists_ids=(usage.id,), time_match_ids=(usage.id,), magnitude_ids=(usage.id,),
                         chain_closed_ids=(usage.id, limit.id))
    target = saturation.target_object(usage, limit)
    root = RootCause(title=str(limit.metric), app_view="", db_mechanism="", primary_object=target,
                     evidence_ids=(usage.id, limit.id), confirm_check=check)
    if any(True for _ in grounding.proof_errors(root, ledger)):
        return None
    return ReadyProof(KIND_SATURATION, target, root.evidence_ids, check, (usage, limit))


def _idle_lead(lead, ledger) -> Optional[ReadyProof]:
    """会话数那条作存在性与量级,近 10 分钟新开那条作时间吻合,两条一起作因果闭环(只有概况时都是概况);按证据门核对过才给。"""
    check = ConfirmCheck(exists_ids=(lead.count.id,), time_match_ids=(lead.recent.id,), magnitude_ids=(lead.count.id,),
                         chain_closed_ids=lead.ids)
    extra = (lead.head.id,) if lead.head is not None and lead.head.id not in lead.ids else ()
    root = RootCause(title=idle_txn.LEAD_TITLE, app_view="", db_mechanism="", primary_object=lead.target,
                     evidence_ids=(*lead.ids, *extra), confirm_check=check)
    if any(True for _ in grounding.proof_errors(root, ledger)):
        return None
    used = tuple({it.id: it for it in (lead.count, lead.recent, lead.head) if it is not None}.values())
    return ReadyProof(KIND_IDLE_LEAD, lead.target, root.evidence_ids, check, used, lead)


def _anchor(item, ledger) -> str:
    """组合的主要对象:问题点名了的那个,其次第一个「模式.对象」名,都没有时第一个对象。"""
    names = [o for o in item.objects if o and "=" not in o]
    named = [o for o in names if grounding.names_object(o, ledger.query_text or "")]
    return (named or [o for o in names if "." in o] or list(item.objects) or [""])[0]


def _persistent(item, ledger) -> Optional[ReadyProof]:
    """持久状态那一条作存在性、时间吻合(状态持续存在)、量级与因果闭环;按证据门核对过才给。"""
    kind = persistent_state.state_of(item, ledger)
    if kind is None or not item.objects:
        return None
    check = ConfirmCheck(exists_ids=(item.id,), time_match_ids=(item.id,), magnitude_ids=(item.id,), chain_closed_ids=(item.id,))
    root = RootCause(title=kind.label, app_view="", db_mechanism="", primary_object=_anchor(item, ledger),
                     evidence_ids=(item.id,), confirm_check=check)
    if any(True for _ in grounding.proof_errors(root, ledger)):
        return None
    return ReadyProof(KIND_PERSISTENT, root.primary_object, root.evidence_ids, check, (item,), kind)


def proof_hint_lines(proof) -> List[str]:
    """退回提示里的现成组合一句;proof 为 None 时为空列表。也收 rc7 的 (分项读数, 统计重置记录)。"""
    if not proof:
        return []
    combo = proof if isinstance(proof, ReadyProof) else _breakdown(*proof)
    fields = (json.dumps(combo.primary_object, ensure_ascii=False), json.dumps(list(combo.evidence_ids)),
              json.dumps(combo.check.to_dict(), ensure_ascii=False))
    if combo.kind == KIND_BREAKDOWN:
        reading, reset = combo.items
        return [PROOF_HINT % (reading.id, reset.id, *fields)]
    if combo.kind == KIND_IDLE_LEAD:
        lead = combo.lead
        count, recent = lead.count, lead.recent
        if count is recent:
            return [IDLE_LEAD_HEAD_HINT % (count.id, lead.sessions, lead.total, lead.share_pct, lead.recent_n, *fields)]
        return [IDLE_LEAD_HINT % (count.id, lead.sessions, lead.total, lead.share_pct, recent.id, lead.recent_n, *fields)]
    if combo.kind == KIND_PERSISTENT:
        return [PERSISTENT_HINT % (combo.items[0].id, combo.lead.label, *fields)]
    usage, limit = combo.items
    return [SATURATION_HINT % (usage.id, combo.primary_object, usage.metric, usage.value, limit.id, limit.metric,
                               limit.value, *fields)]


def proof_gap(ledger) -> Optional[ProofGap]:
    """还差一条才能确证时点名下一步;没有这种缺口或核对出错时为 None。有现成组合时调用方不用它。"""
    try:
        parts = [*_reset_gap(ledger), *_limit_gaps(ledger)]
    except _HINT_ERRORS:
        _LOG.debug("退回提示的缺口核对失败", exc_info=True)
        return None
    if not parts:
        return None
    return ProofGap(tuple(line for line, _items in parts), tuple(it for _line, items in parts for it in items))


def gap_hint_lines(gap: Optional[ProofGap]) -> List[str]:
    return list(gap.lines) if gap else []


def _measured(item) -> bool:
    return item.kind == "measured" and item.confirmed


def _reset_gap(ledger) -> List[Tuple[str, Tuple[Any, ...]]]:
    """有分项悬殊的读数、台账里没有统计重置时刻那条记录:点名先记一次变更概况。"""
    if not grounding.SEPARATES_CLOSES_CHAIN or readings.stats_reset(ledger.items)[1]:
        return []
    reading = next((it for it in ledger.items if _measured(it) and readings.separates(it)), None)
    return [(RESET_GAP_HINT % reading.id, (reading,))] if reading else []


def _limit_gaps(ledger) -> List[Tuple[str, Tuple[Any, ...]]]:
    """有库级 / 账号级上限读数、没有同一对象的合计:能照做的写明条目、分组列与求和列,否则用通用说法。"""
    if not grounding.SATURATION_CLOSES_CHAIN:
        return []
    return [_limit_line(step) for step in saturation.total_steps([it for it in ledger.items if _measured(it)])]


def _limit_line(step: saturation.TotalStep) -> Tuple[str, Tuple[Any, ...]]:
    limit = step.limit
    parts = LIMIT_GAP_PARTS % "、".join("[%s]" % it.id for it in step.rows) if step.rows else ""
    head = LIMIT_GAP_HEAD % (limit.id, step.scope, step.target, limit.metric, limit.value, parts)
    if not step.entry:
        return head + LIMIT_GAP_GENERIC + LIMIT_CLOSES, (limit,)
    how = "数行数" if step.column == "*" else "对 %s 求和" % step.column
    run = step.overview or step.rows[0]
    step_line = LIMIT_GAP_STEP % (step.entry, step.entry, run.id, saturation.total_sql(step), step.key, how)
    extra = (step.overview,) if step.overview else ()
    return head + step_line + LIMIT_CLOSES, (limit, *extra, *step.rows)


def excerpt_items(items: Sequence[Any], proof: Any = None) -> List[Any]:
    """台账原文摘录的顺序:现成组合 / 缺口用到的记录、白名单读数、其余实测;只收已确认的实测记录,各组内保持台账顺序。
    proof 可以是 ReadyProof、ProofGap,或 rc7 的 (分项读数, 统计重置记录)。"""
    measured = [it for it in items if _measured(it)]
    focus = getattr(proof, "items", None)
    first = {it.id for it in (focus if focus is not None else proof or ())}
    ranked = sorted(enumerate(measured), key=lambda pair: (
        0 if pair[1].id in first else 1 if readings.is_wl(pair[1]) else 2, pair[0]))
    return [it for _index, it in ranked]
