"""「待人工确认」条目(设计 §6:不写对读者的话,改成一段「待人工确认」)。

条目由脚本按台账、结论与编排状态算出,写作素材给出、正文逐条写到(可按上下文改成通顺的话);
条目本身就写成人话(「要确认是不是 X 造成的，还需要……」),不写「潜在根因「X」还差：」这类字段拼接 —— 模型常原样照抄。
状态注释里的 needs_human 就是条数,
两边同一个函数算,不会对不上。条目只收「本次查不实、要人去核」的事,不收「处置要审批」这类流程事项:
  - 潜在根因:还差哪项证据才能确证;
  - 还不能确定根因:缺什么证据;
  - 告警核实为指标不符 / 未复现:告警规则与指标口径要人核对;
  - 本次调用报错 / 被拒的平台接口与库内脚本:要人核对授权、补看;本次没执行的:写明可用什么补查
    (按调用记录核对,见 call_gaps.py;推理上还差的证据不算调用,处置后才能验证的事放到复验步骤);
  - 触发方说法里本次没有实测印证的部分。
"""
from __future__ import annotations

import re
from typing import Any, List, Mapping, Optional, Sequence, Tuple

MAX_ITEMS = 6
MAX_LABEL_CHARS = 40
SHORT_TITLE_CHARS = 24                # 标题比这长(常带一串数字)时改用主对象称呼,免得照抄进正文又长又重复
DEFAULT_MISSING = "另一类独立来源的证据（比如平台侧的记录）"
_SENTENCE = re.compile(r"[。；;！!？?\n]")
# 「还需要：」后面接的缺口去掉自带的引子(v1.7.8):提交者写的 missing 常以「缺少 / 还差 / 尚未 / 需要」开头,
# 拼起来成了「还需要：缺少……」
_GAP_LEAD = re.compile(r"^(?:还)?(?:需要|缺少|缺(?![乏失陷])|差|尚未)[ \t]*")
UNCHECKED_LABELS = {"triage": "库内首诊", "platform_probe": "平台探查", "alertcheck": "告警核实", "onset": "拐点定位",
                    "asked_metrics": "触发原文点名的指标", "login": "登录", "mgmt": "管控平台接口（全部）", "health": "整体体检", "memanalyze": "内存分析"}
_VERDICT_TEXT = {
    "metric_mismatch": "告警说的指标和这次实测的口径对不上（%s），需要有人核对告警规则和指标定义",
    "not_reproduced": "告警描述的现象这次没有复现（%s），需要有人确认告警源是不是误报",
}


def _first_sentence(text: Any) -> str:
    head = _SENTENCE.split(str(text or "").strip(), 1)[0].strip(" ，,：:")
    return head if len(head) <= MAX_LABEL_CHARS else head[:MAX_LABEL_CHARS - 1] + "…"


def root_label(rc: Any) -> str:
    """根因的称呼:标题;标题被证据门的写作校正摘掉时(数字、说法没出处),依次用主对象、机制 / 应用视角 / 影响的
    第一句兜底;都没有为空串(调用方就不写引号,不输出「」)。"""
    for field in ("title", "primary_object", "db_mechanism", "app_view", "impact"):
        got = _first_sentence(getattr(rc, field, "")) if field != "title" else str(getattr(rc, field, "") or "").strip()
        if got:
            return got
    return ""


def short_label(rc: Any) -> str:
    """「待人工确认」里的称呼:短标题;标题太长(常带一串数字、与正文重复)时用主对象;再不行取标题的第一小句;
    都没有为空串。不截断出省略号 —— 截断后的半句照抄进正文最难看。"""
    title = str(getattr(rc, "title", "") or "").strip()
    if title and len(title) <= SHORT_TITLE_CHARS:
        return title
    obj = str(getattr(rc, "primary_object", "") or "").strip()
    if obj and len(obj) <= MAX_LABEL_CHARS:
        return obj
    head = _SENTENCE.split(title, 1)[0].split("，", 1)[0].strip() if title else ""
    if head and len(head) <= SHORT_TITLE_CHARS:
        return head
    return root_label(rc) if not title and len(root_label(rc)) <= MAX_LABEL_CHARS else ""


def evidence_gap(text: str) -> str:
    """复发条件属于分析正文，单列的这句话不作为取数失败或人工任务。"""
    return re.sub(r"[；;。]\s*统计(?:信息)?、参数和数据分布不变时，下次(?:\s+\d\d?:\d\d\s+)?(?:同条件)?执行仍可能(?:选到同类计划|复发)[。.)）]?$",
                  "", str(text or "").strip())


def _root_item(rc: Any, ledger: Any = None) -> str:
    """还差的证据:处置执行后才能验证的小句不算(只读巡检做不了,放到复验步骤);剩下为空时按缺的确证条件写。"""
    from .call_gaps import split_after_change
    name = short_label(rc)
    missing = split_after_change(evidence_gap(rc.missing))[0] or _default_missing(rc, ledger)
    missing = _GAP_LEAD.sub("", missing, count=1) or missing
    if name:
        return "要确认是不是「%s」造成的，还需要：%s" % (name, missing)
    return "要确认这个原因，还需要：%s" % missing


def _default_missing(rc: Any, ledger: Any) -> str:
    """判断里没写 missing:有台账时按缺的确证条件写,已取得的来源不写成缺口(v1.7.7 P4b);
    没有台账(老调用方)沿用原来的说法。"""
    if ledger is None:
        return DEFAULT_MISSING
    from ..evidence.missing_text import default_missing
    return default_missing(rc, ledger)


def _root_items(judgment: Any, ledger: Any = None) -> List[str]:
    status = getattr(judgment, "status", "")
    if status == "potential":
        return [_root_item(rc, ledger) for rc in judgment.confirmed_root_causes()]
    if status == "inconclusive" and judgment.inconclusive is not None:
        return ["根因还定不下来，还缺：%s" % (judgment.inconclusive.missing_evidence or "能确证的实测证据")]
    return []


def label(name: str) -> str:
    """状态注释里的机读名 → 「待人工确认」里的人话名:编排各路用中文名,管控接口用登记的来源名。"""
    if name in UNCHECKED_LABELS:
        return UNCHECKED_LABELS[name]
    if name.startswith("api."):
        try:
            from ..mgmt.apis import source
            return source(name)
        except ImportError:
            return name
    return name


def _unchecked_item(unchecked: Sequence[Any]) -> List[str]:
    """调用缺口:收尾核对过的(call_gaps.Gap)按类写;只给名字的(老调用方)按名字认。"""
    from . import call_gaps
    gaps = [u for u in unchecked if isinstance(u, call_gaps.Gap)]
    return call_gaps.items(gaps + list(call_gaps.legacy(u for u in unchecked if not isinstance(u, call_gaps.Gap))))


def _claim_items(claims: Sequence[Mapping[str, Any]], measured_slots: Sequence[str]) -> List[str]:
    out = []
    for claim in claims:
        if claim.get("slot") in measured_slots:
            continue
        out.append("触发方说的「%s」，这次没有实测能印证，需要再核实" % str(claim.get("summary") or "")[:60])
    return out[:2]


def items(judgment: Optional[Any], *, verdict: str = "n/a", verdict_basis: str = "",
          unchecked: Sequence[Any] = (), claims: Sequence[Mapping[str, Any]] = (),
          measured_slots: Sequence[str] = (), ledger: Any = None) -> Tuple[str, ...]:
    out: List[str] = []
    if judgment is not None:
        out += _root_items(judgment, ledger)
    if verdict in _VERDICT_TEXT:
        out.append(_VERDICT_TEXT[verdict] % (verdict_basis or "见核实结论"))
    out += _unchecked_item(unchecked)
    out += _claim_items(claims, measured_slots)
    return tuple(dict.fromkeys(out))[:MAX_ITEMS]


def from_state(judgment: Optional[Any], state: Mapping[str, Any], *, ledger: Any = None) -> Tuple[str, ...]:
    """按 state.json(或台账的巡检标记)里的核实结论、查不了的部分与待核实说法算条目。"""
    from . import call_gaps
    slots = state.get("slots") if isinstance(state.get("slots"), Mapping) else {}
    measured = [k for k, v in slots.items() if isinstance(v, Mapping) and v.get("state") == "measured"]
    calls = call_gaps.records(state)
    unchecked = calls.gaps if calls is not None else tuple(state.get("collection_gaps", state.get("unchecked")) or ())
    return items(judgment, verdict=str(state.get("alert_verdict") or "n/a"),
                 verdict_basis=str(state.get("alert_basis") or ""),
                 unchecked=unchecked, claims=tuple(state.get("claims") or ()),
                 measured_slots=measured, ledger=ledger)
