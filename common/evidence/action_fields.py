"""自拟处置的字段别名(v1.7.7):提交 JSON 里把处置写在别的字段名下时,读成 ActionItem 认的字段。

**为什么。** 模型自拟处置时常把正文写在 action / detail / command 下,优先级写成 tier,风险写成一句话,
执行方与审批写成「DBA / 对象属主（omm）或管理员」「生产 DDL 变更审批」这类自由文本。schema.ActionItem.from_dict
只认 text、risk 只收对象、owner 不在枚举里就删,整条处置因「处置动作正文为空」不采用,五要素随之丢失。

这里只在 submission._shape 里做格式归一,schema 仍只认原字段:
- text 为空时依次取 TEXT_FIELDS 里第一个有内容的字段作正文,title 只作兜底;
- tier 读作 priority(priority 没写或写的不是 P0 / P1 / P2 / INFO 时);rc_id 读作 root_cause_id(没写 root_cause_id 时);
  字符串 risk 读作 risk_reason,对象 risk 照旧;
- 自由文本的 owner / approval 按词归到枚举;归不了的原文并进 note,字段本身去掉,整条处置照常采用。
每归一一处给一条修正 (字段, 原文, 新值, 缘由),原文一律留空:读到的内容照常作写作依据,不进「未作为写作依据」一节。
新建 dict,不改提交的原记录。纯函数。
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional, Tuple

from .schema import ACTION_APPROVALS, UNKNOWN_ACTION_FIELD, VALID_OWNERS, VALID_PRIORITIES

TEXT_FIELDS = ("action", "detail", "command", "description", "content", "step")
TITLE_FIELD = "title"
PRIORITY_ALIAS = "tier"
ROOT_ALIAS = "rc_id"
TEXT_REASON = "已按 text 读取 %s 字段"
PRIORITY_REASON = "已按 priority 读取 tier 字段"
ROOT_REASON = "已按 root_cause_id 读取 rc_id 字段"
RISK_REASON = "已按 risk_reason 读取字符串 risk"
OWNER_REASON = "已按 owner=%s 读取执行方原文"
APPROVAL_REASON = "已按 approval=%s 读取审批原文"
NOTE_REASON = "执行方 / 审批原文归不到枚举，留在 note"
OWNER_NOTE = "执行方原文：%s"
APPROVAL_NOTE = "审批原文：%s"
NOTE_JOIN = "；"

# 执行方:点到 DBA(含属主、管理员)、应用(开发、研发、业务)、运维的哪几方。应用与另一方同时点到算 both
_OWNER_CUES = (
    ("dba", re.compile(r"dba|数据库管理员|属主|管理员", re.I)),
    ("app", re.compile(r"应用|开发|研发|业务|(?<![a-z])app(?![a-z])", re.I)),
    ("ops", re.compile(r"运维|(?<![a-z])(?:ops|sre)(?![a-z])", re.I)),
)
# 审批:先认驳回、不需要、已取得,其余写了审批 / 评审 / 变更流程的都是待审批
_APPROVAL_CUES = (
    ("已被驳回", re.compile(r"驳回|拒绝|未获批|未通过")),
    ("不需要", re.compile(r"无需|不需要|不用|免审|不必")),
    ("需要且已取得", re.compile(r"已(?:经)?(?:取得|获得?|通过|批准)|审批(?:已)?通过")),
    ("需要且待审批", re.compile(r"审批|评审|审核|批准|报批|变更流程|变更单|工单|发版|上线流程|发布流程")),
)


def _plain(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return NOTE_JOIN.join(v.strip() for v in value if v.strip())
    return ""


def owner_value(text: str) -> Optional[str]:
    """执行方自由文本归到 VALID_OWNERS;一方都没点到时为 None。"""
    hits = [name for name, cue in _OWNER_CUES if cue.search(text)]
    if not hits:
        return None
    if "app" in hits and len(hits) > 1:
        return "both"
    return hits[0]


def approval_value(text: str) -> Optional[str]:
    """审批自由文本归到 ACTION_APPROVALS;认不出时为 None。"""
    if text in ACTION_APPROVALS and text != UNKNOWN_ACTION_FIELD:
        return text
    return next((value for value, cue in _APPROVAL_CUES if cue.search(text)), None)


def _body(act: dict, path: str, notes: list) -> None:
    if _plain(act.get("text")):
        return
    for key in (*TEXT_FIELDS, TITLE_FIELD):
        value = _plain(act.get(key))
        if value:
            act["text"] = value
            notes.append((path + ".text", "", value, TEXT_REASON % key))
            return


def _priority(act: dict, path: str, notes: list) -> None:
    given = str(act.get("priority") or "").strip().upper()
    tier = str(act.get(PRIORITY_ALIAS) or "").strip().upper()
    if given not in VALID_PRIORITIES and tier in VALID_PRIORITIES:
        act["priority"] = tier
        notes.append((path + ".priority", "", tier, PRIORITY_REASON))


def _root(act: dict, path: str, notes: list) -> None:
    given, alias = _plain(act.get("root_cause_id")), _plain(act.get(ROOT_ALIAS))
    if not given and alias:
        act["root_cause_id"] = alias
        notes.append((path + ".root_cause_id", "", alias, ROOT_REASON))


def _risk(act: dict, path: str, notes: list) -> None:
    risk = act.get("risk")
    if not isinstance(risk, str):
        return
    del act["risk"]
    if risk.strip() and not _plain(act.get("risk_reason")):
        act["risk_reason"] = risk.strip()
        notes.append((path + ".risk_reason", "", risk.strip(), RISK_REASON))


def _enum(act: dict, path: str, notes: list, key: str) -> Optional[str]:
    """owner / approval 归一;归不了时去掉字段,返回要并进 note 的一句。"""
    raw = act.get(key)
    if raw is None or raw == "":
        return None
    text = raw.strip() if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    if key == "owner":
        if text.lower() in VALID_OWNERS:
            return None
        value, reason, note = owner_value(text), OWNER_REASON, OWNER_NOTE
    else:
        if text in ACTION_APPROVALS:
            return None
        value, reason, note = approval_value(text), APPROVAL_REASON, APPROVAL_NOTE
    if value:
        act[key] = value
        notes.append((path + "." + key, "", value, reason % value))
        return None
    del act[key]
    return note % text


def normalize(record: Mapping[str, Any], path: str) -> Tuple[dict, tuple]:
    """一条处置记录归一后的新 dict 与修正列表 ((字段, 原文, 新值, 缘由), …)。什么都不用改时修正为空。"""
    act = dict(record)
    notes: list = []
    _body(act, path, notes)
    _priority(act, path, notes)
    _root(act, path, notes)
    _risk(act, path, notes)
    kept = [line for line in (_enum(act, path, notes, "owner"), _enum(act, path, notes, "approval")) if line]
    if kept:
        note = NOTE_JOIN.join(filter(None, (_plain(act.get("note")), *kept)))
        act["note"] = note
        notes.append((path + ".note", "", note, NOTE_REASON))
    return act, tuple(notes)


__all__ = ["TEXT_FIELDS", "approval_value", "normalize", "owner_value"]
