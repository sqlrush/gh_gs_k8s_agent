"""对根因对象的人工平台操作(v1.7.0)。

根因在平台的配置上(如自动备份策略被改到业务时段)时,处置是「在管控平台把备份窗口改回夜间」「开启备份流控」这类
平台操作。原来写作投影里没有「平台操作」这一类:分句里的「开启备份流控」点不到实测里的对象,整条处置被悄悄丢掉,
素材只剩「本次没有能落地的处置建议」。现在按下面的条件认,条件要严:
  1. 点名根因对象:处置正文或 target 写到根因的 primary_object(如「自动备份策略」);
  2. 写明需人工在管控平台操作(或按变更流程),且 manual 为真;
  3. 写明操作内容:「改回 / 改为 / 调整为……」后面写改成什么(时段、数值、「夜间」「原值」……),
     「开启 / 关闭 / 启用 / 停用……」后面写开关的是什么(如「备份流控」)。
三条都满足就照写采用;缺哪样由证据门明确退回(gate3.platform_action)并说缺什么。
只看提到管控平台 / 平台上 / 按变更流程、又有平台操作动词的处置;调参数、结束会话各有自己的规则,不走这里。纯函数。
"""
from __future__ import annotations

import re
from typing import List, Optional

from ..kb.text import normalize

RULE = "gate3.platform_action"
_PLATFORM = re.compile(r"管控平台|平台上|在平台|控制台|按变更流程|变更流程")
_SET = r"改回|改为|改成|改到|调回|调整为|调整到|设为|设置为|设成|恢复为|恢复到"
_SWITCH = r"开启|打开|启用|关闭|关掉|停用"
_VERB = re.compile(r"(%s|%s)" % (_SET, _SWITCH))
_MANUAL = re.compile(r"需人工(?:在(?:管控)?平台(?:上)?)?(?:操作|执行)|人工在(?:管控)?平台|按变更流程")
_VALUE = re.compile(r"\s*(?:为|成|到|至)?\s*(?:`[^`]+`|['\"「][^'\"」]+['\"」]|\d{1,2}:\d{2}(?:\s*[-~–至到]\s*\d{1,2}:\d{2})?|"
                    r"\d+(?:\.\d+)?\s*[A-Za-z%]*|夜间|凌晨|低峰|业务低峰|原值|原来的|变更前|默认值|不限速)")
_FEATURE = re.compile(r"\s*(?:`[^`]+`|[㐀-鿿A-Za-z_]{2,})")
_EXCLUDED_KINDS = ("调参数", "结束会话")
_CLAUSE = re.compile(r"[，,；;。]")
_READ = re.compile(r"核实|核对|确认|评估|复查|查看|观察")


def applies(act) -> bool:
    """这条处置是不是平台操作:提到管控平台 / 按变更流程,有平台操作动词,不是调参数、结束会话。"""
    text = getattr(act, "text", "") or ""
    return act.kind not in _EXCLUDED_KINDS and bool(_PLATFORM.search(text)) and bool(_VERB.search(text))


def _names(text: str, obj: str) -> bool:
    return bool(obj) and normalize(obj).strip("`") in normalize(text).replace("`", "")


def _content_gaps(text: str) -> List[str]:
    gaps = []
    for hit in _VERB.finditer(text):
        tail = text[hit.end():hit.end() + 40]
        pattern = _VALUE if re.fullmatch(_SET, hit[1]) else _FEATURE
        if not pattern.match(tail):
            gaps.append("「%s」后面要写%s" % (hit[1], "改成什么（时段、数值、「夜间」「原值」等）" if pattern is _VALUE
                                               else "开关的是什么（如「备份流控」）"))
    return gaps


def gaps(act, root_object: str) -> List[str]:
    """平台操作缺的条件(空 = 齐了)。root_object 为空(巡检异常等没有根因)时不查点名。"""
    text, target = act.text or "", act.target or ""
    out = []
    if root_object and not (_names(text, root_object) or _names(target, root_object)):
        out.append("要点名根因对象「%s」" % root_object)
    prose = " ".join((text, act.why or "", act.risk_reason or "", *act.kb_conditions))
    if not _MANUAL.search(prose) or not act.manual:
        out.append("要写明「需人工在管控平台操作」（或按变更流程），并把 manual 填 true")
    return out + _content_gaps(text)


def reason(act, root_object: str) -> str:
    found = gaps(act, root_object)
    return "平台操作类处置的条件不全：" + "；".join(found) if found else ""


def accepted(act, root_object: str, rows) -> bool:
    """整条处置能按平台操作照写采用:条件齐了,每个分句是平台操作、核实 / 评估类前置,或只写需人工操作;数字有出处。"""
    from .grounding import _SPECULATION, ungrounded_number
    text = act.text or ""
    if not applies(act) or gaps(act, root_object) or _SPECULATION.search(text):
        return False
    masked = re.sub(r"[（(][^（）()]*[)）]", lambda m: m[0].replace("，", " ").replace(",", " "), text)
    for part in filter(str.strip, _CLAUSE.split(masked)):
        if not (_VERB.search(part) or _READ.search(part) or _MANUAL.search(part)):
            return False
    return not ungrounded_number(re.sub(r"\d{1,2}:\d{2}", "", text), rows)


def root_object(act, roots, ledger) -> Optional[str]:
    from .grounding import resolve_action_root
    root = resolve_action_root(act, roots, ledger) if roots else None
    return root.primary_object if root is not None else ""


def gate_errors(ledger, judgment):
    """(字段, 规则, 原因):平台操作类处置缺条件时明确退回。"""
    roots = judgment.confirmed_root_causes() if judgment.status in ("confirmed", "potential") else ()
    for i, act in enumerate(judgment.actions):
        if act.candidate_id or not applies(act):
            continue
        why = reason(act, root_object(act, roots, ledger))
        if why:
            yield "actions[%d].text" % i, RULE, why
