"""截止收尾的「处置方向（需人工执行）」(v1.7.7,evidence/degraded.py 的 conclusion_lines 调用)。

现场(v1.7.6 回放 WL-03):「还不能确定根因」的收尾按设计不写处置。可截止时台账里常已有明确的风险对象 —— 事务中空闲的
会话、阻塞源会话、失控的长语句会话、占着大量内存的会话……这时用户最需要止血方向,收尾里却只剩「请 DBA 核对超时设置」。
现在:问的是此刻、首诊处置候选(candidates.action_candidates)里有针对这类对象的 P0 止血时,收尾在结论与下一步之间
给一段处置方向:先说这是止血、不是根因结论,再写对象,由谁在什么确认之后做(候选原句),审批,应用侧做不了时的人工后备
(knowledge.manual_fallback / 知识库条件后备那条;事务中空闲按语句归并的是「经应用方确认可放弃后由 DBA 结束这些会话」),
风险,回退或不可回退,复验 —— 五项照 AGENTS.md 的写法写进一段话,不写成「风险：」这类标签。
按对象类型取说法(KINDS),不按题号。不在这里写的:改语句、建索引、调参数、收集统计信息(生产变更,不当止血)、
空闲连接大户(连接池配置)、过去时段的问题(此刻的对象说明不了当时)、下一步里已经写了人工执行的止血(自治事务排队的
限流这类,不重复)。只读台账,不连库。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import cpu_rank, lock_dup, lock_hot, replication, running_mem, running_sql, vacuum_root
from . import idle_txn as tidle
from .knowledge import _absolute_ban, root_state

TITLE = "**处置方向（需人工执行）**"
NOT_ROOT = "这一步是止血，不是根因结论：先控制住%s，根因仍按下面的下一步确证。"
APPROVED = "%s，须经审批后人工执行。"
UNAPPROVED = "%s，由人工执行。"
VERIFY = "做完后复验，%s"
FALLBACK = "%s时，由 %s %s（%s），%s。"
KB_FALLBACK = "%s时，由 %s %s，%s。"
KB_CONDITION = "应用侧回收不了"
IDLE_FALLBACK = ("应用侧回收不了时，经应用方确认这些事务可以放弃后，由 DBA 人工结束这些空闲事务会话（未提交的改动会回滚），"
                 "须取得针对这些会话的审批。")
# 回退或不可回退(五项里的「回退」):做了之后能不能撤回。只等事务收尾、没有变更时不写(v1.7.8:原先写
# 「一般无需回退」,取消排队 DDL、推迟维护也补这半句,回答照抄成套话)
SETTLE_UNDO = "提交或回滚一经执行不可撤销。"
SETTLE_END_UNDO = "提交、回滚或结束会话一经执行都不可撤销。"
WAIT_UNDO = ""
WAIT_END_UNDO = "结束会话一经执行不可撤销。"
CANCEL_UNDO = "取消一经执行不可撤销。"
CANCEL_END_UNDO = "取消或断开会话一经执行都不可撤销。"
RESUME_UNDO = "暂停或降并发可以回退，恢复原来的并发即可。"
POSTPONE_UNDO = "取消或撤回只是推迟这些操作，清理完成后重做即可。"
QUEUED_DDL_UNDO = "这条 DDL 还没拿到锁、没改动数据，取消后改到低峰重做即可。"
THROTTLE_UNDO = "限流可以回退，恢复原来的节奏即可。"
EXCLUDED_KINDS = frozenset({"改语句", "建索引", "调参数", "收集统计信息"})
ALREADY = re.compile(r"人工(?:执行|对|结束|断开|取消|清理|处理|限流)")
IDLE_GROUP = "idle_group"
QUEUED_DDL = "queued_ddl"
IIT = "idle in transaction"
# 问题里点名的账号(v1.7.7,例如「调度账号 sched_user 发的」):处置对象就是会话自己那条语句的几类
# 只取提到这些账号的候选;阻塞源、事务中空闲、排他 DDL 照旧(点名的账号往往是被挡的一方)
_ACCOUNT = re.compile(r"(?:账号|帐号|用户名|用户|角色)\s*[:：]?\s*`?([A-Za-z_][\w$]{0,62})"
                      r"|(?<![\w$])([A-Za-z_][\w$]{0,62})`?\s*(?:账号|帐号|用户(?!都|们|侧|那边))", re.ASCII)
SELF_KINDS = frozenset({"runaway", "memory", "cpu", "writer"})


@dataclass(frozen=True)
class Kind:
    noun: str             # 对象说法:%s 是处置对象(会话号、语句号);事务中空闲按语句归并另拼
    undo: str             # 没有结束 / 断开会话的后备时的回退说法
    undo_ended: str = ""  # 有结束 / 断开会话的后备时的回退说法(空串时同 undo)


KINDS: Mapping[str, Kind] = {
    IDLE_GROUP: Kind("停在%s之后的 %d 个事务中空闲会话", SETTLE_UNDO, SETTLE_END_UNDO),
    "blocker": Kind("阻塞源会话 %s", SETTLE_UNDO, SETTLE_END_UNDO),
    "blocker_active": Kind("阻塞源会话 %s", WAIT_UNDO, WAIT_END_UNDO),
    "hot_queue": Kind("在同一对象上高频排队的批量作业（阻塞链根部 %s 的事务很短、持锁者在轮换）", RESUME_UNDO),
    "dup": Kind("被重复拉起、两份相互等锁的同一过程（阻塞链根部 %s）", CANCEL_UNDO),
    "vacuum": Kind("被自动清理挡住的 DDL 或手工维护（%s）", POSTPONE_UNDO),
    QUEUED_DDL: Kind("排在持锁会话后面的排他 DDL（%s）", QUEUED_DDL_UNDO),
    "memory": Kind("占着大量动态内存的长语句会话 %s", CANCEL_UNDO, CANCEL_END_UNDO),
    "runaway": Kind("长时间执行、以磁盘读写为主的语句会话 %s", CANCEL_UNDO, CANCEL_END_UNDO),
    "replay": Kind("挡住备库回放的查询会话 %s", CANCEL_UNDO),
    "writer": Kind("推高日志生成的大批量写入会话 %s", THROTTLE_UNDO),
    "cpu": Kind("此刻集中占用 CPU 的语句 %s", THROTTLE_UNDO),
}
_BY_SOURCE = {running_mem.SOURCE: "memory", running_sql.SOURCE: "runaway", replication.CONFLICT_SOURCE: "replay",
              replication.WRITER_SOURCE: "writer", cpu_rank.SESSION_SOURCE: "cpu"}
Chosen = Tuple[Mapping[str, Any], Any, str]


def kind_of(item: Any, row: Mapping[str, Any], items: Iterable[Any]) -> str:
    """处置候选的对象类型(KINDS 的键);不是会话 / 作业这类风险对象时返回空串。"""
    if row.get("queued_ddl"):
        return QUEUED_DDL
    if item.category == tidle.GROUP_DIM and tidle.lead_of(item, tuple(items)) is not None:
        return IDLE_GROUP
    if item.source == vacuum_root.LOCK_SOURCE:
        if vacuum_root.kind(item):
            return "vacuum"
        if lock_hot.rotating(item):
            return "hot_queue"
        if lock_dup.duplicate_statement(item):
            return "dup"
        return "blocker" if root_state(item) == IIT else "blocker_active"
    return _BY_SOURCE.get(item.source, "")


def named_accounts(query: str) -> FrozenSet[str]:
    """问题里点名的账号(「账号 / 用户 / 角色 X」「X 账号」)。"""
    return frozenset(a or b for a, b in _ACCOUNT.findall(query or ""))


def _mentions(item: Any, row: Mapping[str, Any], names: Iterable[str]) -> bool:
    act = row.get("action") or {}
    text = " ".join([str(getattr(item, "summary", "")), *map(str, getattr(item, "objects", ()) or ()),
                     str(act.get("target") or ""), str(act.get("text") or "")])
    return any(re.search(r"(?<![\w$.])" + re.escape(n) + r"(?![\w$])", text, re.I | re.ASCII) for n in names if n)


def _on_scope(item: Any, row: Mapping[str, Any], kind: str, accounts: FrozenSet[str], focus: Sequence[str]) -> bool:
    """候选和问题里点名的账号、收尾结论的对象对得上(v1.7.7);两者都没有时不挡。"""
    if focus and not _mentions(item, row, focus):
        return False
    return not (accounts and kind in SELF_KINDS and not _mentions(item, row, accounts))


def pick(rows: Sequence[Mapping[str, Any]], by_id: Mapping[str, Any], items: Iterable[Any], *,
         accounts: FrozenSet[str] = frozenset(), focus: Sequence[str] = ()) -> Optional[Chosen]:
    """按候选次序取第一条针对风险对象的 P0 止血;同一根会话排着排他 DDL 时先取消 DDL(与默认模板同一次序)。
    accounts:问题里点名的账号;focus:收尾结论落在的对象(计划变化的语句与表),给了时候选要提到其中之一。"""
    items = tuple(items)
    eligible: List[Chosen] = []
    for row in rows:
        act = row.get("action") or {}
        if act.get("priority") != "P0" or act.get("role") != "止血" or act.get("kind") in EXCLUDED_KINDS:
            continue
        item = by_id.get(row.get("cause_candidate_id"))
        kind = kind_of(item, row, items) if item is not None else ""
        if kind and _on_scope(item, row, kind, accounts, focus):
            eligible.append((row, item, kind))
    if not eligible:
        return None
    cause = eligible[0][0].get("cause_candidate_id")
    return next((e for e in eligible if e[2] == QUEUED_DDL and e[0].get("cause_candidate_id") == cause), eligible[0])


def banned(ledger: Any, item: Any) -> bool:
    """本问题检索到的知识库条文明确禁止结束会话(与 knowledge.manual_fallback 同一判断)。"""
    from .candidates import _kb_rows

    return any(_absolute_ban(row, body) for _, row, body in _kb_rows(ledger, item))


def _clause(text: Any) -> str:
    return str(text or "").strip().rstrip("。")


def _sentence(text: Any) -> str:
    body = _clause(text)
    return body + "。" if body else ""


def _object(kind: str, item: Any, act: Mapping[str, Any], items: Sequence[Any], label: Callable[[Any], str]) -> str:
    if kind == IDLE_GROUP:
        lead = tidle.lead_of(item, items)
        return KINDS[kind].noun % (label(lead.target) or "同一类语句", lead.sessions)
    return KINDS[kind].noun % _clause(act.get("target"))


def _fallback(kind: str, row: Mapping[str, Any], item: Any, ledger: Any) -> str:
    manual = row.get("manual_fallback")
    if isinstance(manual, Mapping):
        return FALLBACK % (manual["condition"], manual["executor"], manual["operation"], manual["consequence"],
                           manual["approval"])
    options = [o for o in row.get("conditional_fallbacks") or () if isinstance(o, Mapping)]
    if options:
        first = options[0]
        return KB_FALLBACK % (_clause(first.get("condition")) or KB_CONDITION, first["executor"], first["operation"],
                              first["approval"])
    if kind == IDLE_GROUP and not banned(ledger, item):
        return IDLE_FALLBACK
    return ""


def paragraph(chosen: Chosen, ledger: Any, label: Callable[[Any], str]) -> str:
    """一段话:止血而非根因 → 对象 → 谁在什么确认之后做、审批 → 人工后备 → 风险 → 回退 → 复验。"""
    row, item, kind = chosen
    act = row["action"]
    spec = KINDS[kind]
    fallback = _fallback(kind, row, item, ledger)
    step = (APPROVED if str(act.get("approval") or "").startswith("需要") else UNAPPROVED) % _clause(act.get("text"))
    verify = VERIFY % _sentence(act.get("verify")) if _clause(act.get("verify")) else ""
    undo = spec.undo_ended if fallback and spec.undo_ended else spec.undo
    return "".join((NOT_ROOT % _object(kind, item, act, tuple(ledger.items), label), step, fallback,
                    _sentence(act.get("risk_reason")), undo, verify))


def lines(ledger: Any, *, live: bool, label: Callable[[Any], str], next_step: str = "",
          focus: Sequence[str] = ()) -> List[str]:
    """收尾里的处置方向一节(前面空一行;没有时空列表)。live:问的是此刻;next_step:收尾已定的下一步;
    focus:收尾结论落在的对象(结论是计划变化时为该语句与计划里的表)。"""
    if ledger is None or not live or ALREADY.search(next_step or ""):
        return []
    from .candidates import action_candidates

    chosen = pick(action_candidates(ledger), ledger.by_id(), ledger.items,
                  accounts=named_accounts(getattr(ledger, "query_text", "")), focus=focus)
    return ["", TITLE, "", paragraph(chosen, ledger, label)] if chosen else []


__all__ = ["KINDS", "SELF_KINDS", "TITLE", "banned", "kind_of", "lines", "named_accounts", "paragraph", "pick"]
