"""「待人工确认」条目(设计 §6:不写对读者的话,改成一段「待人工确认」)。

条目由脚本按台账、结论与编排状态算出,写作素材给出、正文逐条写到(可按上下文改成通顺的话);
条目本身就写成人话(「要确认是不是 X 造成的，还需要……」),不写「潜在根因「X」还差：」这类字段拼接 —— 模型常原样照抄。
状态注释里的 needs_human 就是条数,
两边同一个函数算,不会对不上。条目只收「本次查不实、要人去核」的事,不收「处置要审批」这类流程事项:
  - 潜在根因:还差哪项证据才能确证;
  - 还不能确定根因:缺什么证据;
  - 告警核实为指标不符 / 未复现:告警规则与指标口径要人核对;
  - 本次没查成的平台接口与库内脚本:要人到平台上补看;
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
MAX_UNCHECKED_NAMED = 5
UNCHECKED_LABELS = {"triage": "库内首诊", "platform_probe": "平台探查", "alertcheck": "告警核实", "onset": "拐点定位",
                    "login": "登录", "mgmt": "管控平台接口（全部）"}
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


def _root_item(rc: Any) -> str:
    name = short_label(rc)
    missing = evidence_gap(rc.missing) or DEFAULT_MISSING
    if name:
        return "要确认是不是「%s」造成的，还需要：%s" % (name, missing)
    return "要确认这个原因，还需要：%s" % missing


def _root_items(judgment: Any) -> List[str]:
    status = getattr(judgment, "status", "")
    if status == "potential":
        return [_root_item(rc) for rc in judgment.confirmed_root_causes()]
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


def _unchecked_item(unchecked: Sequence[str]) -> List[str]:
    names = [label(str(u)) for u in unchecked if str(u).strip()]
    if not names:
        return []
    shown = "、".join(names[:MAX_UNCHECKED_NAMED]) + ("等 %d 项" % len(names) if len(names) > MAX_UNCHECKED_NAMED
                                                       else "")
    return ["这次没能查到%s，请权限管理员核对访问范围和授权，DBA 在同一实例、同一业务库复核缺失读数" % shown]


def _claim_items(claims: Sequence[Mapping[str, Any]], measured_slots: Sequence[str]) -> List[str]:
    out = []
    for claim in claims:
        if claim.get("slot") in measured_slots:
            continue
        out.append("触发方说的「%s」，这次没有实测能印证，需要再核实" % str(claim.get("summary") or "")[:60])
    return out[:2]


def items(judgment: Optional[Any], *, verdict: str = "n/a", verdict_basis: str = "",
          unchecked: Sequence[str] = (), claims: Sequence[Mapping[str, Any]] = (),
          measured_slots: Sequence[str] = ()) -> Tuple[str, ...]:
    out: List[str] = []
    if judgment is not None:
        out += _root_items(judgment)
    if verdict in _VERDICT_TEXT:
        out.append(_VERDICT_TEXT[verdict] % (verdict_basis or "见核实结论"))
    out += _unchecked_item(unchecked)
    out += _claim_items(claims, measured_slots)
    return tuple(dict.fromkeys(out))[:MAX_ITEMS]


def from_state(judgment: Optional[Any], state: Mapping[str, Any]) -> Tuple[str, ...]:
    """按 state.json(或台账的巡检标记)里的核实结论、查不了的部分与待核实说法算条目。"""
    slots = state.get("slots") if isinstance(state.get("slots"), Mapping) else {}
    measured = [k for k, v in slots.items() if isinstance(v, Mapping) and v.get("state") == "measured"]
    return items(judgment, verdict=str(state.get("alert_verdict") or "n/a"),
                 verdict_basis=str(state.get("alert_basis") or ""),
                 unchecked=tuple(state.get("collection_gaps", state.get("unchecked")) or ()), claims=tuple(state.get("claims") or ()),
                 measured_slots=measured)
