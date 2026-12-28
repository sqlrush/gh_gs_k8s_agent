"""缺口与台账交叉核对(v1.7.7 P4a):台账里已有实测的来源、对象,不再写成缺口。

1.7.6 会把已取得的数据写成缺口:平台记录已取到仍写「平台侧的记录」,「失效索引 0」已取到
仍写「索引有效性」,库级参数值已在登录档案里仍写「取值尚未核实」、三个时点已有采样仍写「单次采样」。
提交判断里写缺口的字段(潜在根因 missing、缺证的 missing_evidence / next_step)逐项对照台账:
  · 列举里的某一项台账已有实测:删去这一项(列举的引语「尚未核实」「缺少」留给下一项);
  · 参数取值:库级值已取得时改写成「库级取值已取得（参数=值，E…）」,问到会话级的另说「会话级覆盖值还没核实」;
  · 「单次采样」:台账里有几个时点的采样就写几个时点(时点列出来),后面的话照旧;
  · 来源类别(平台侧):台账里有平台记录时删去。
每处改动记一条更正(写明依据编号)。都对不上时原判断原样返回(同一对象)。素材另按 validity_note 给外键列序核对行
补上已取得的失效索引读数,不再照写「可用性未核实」。
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Callable, List, Optional, Tuple

from .corrections import Correction

PLATFORM = re.compile(r"平台侧|平台(?:上)?的?(?:记录|告警|监控|接口|曲线)|管控平台|另一类独立来源")
VALIDITY = re.compile(r"(?:索引|index)[^、，。；]{0,10}(?:有效性|可用性|是否有效|是否失效|是否可用)|indisvalid|失效索引", re.I)
INVALID_READING = re.compile(r"失效索引\s*[:：=]?\s*(\d+)")
SINGLE = re.compile(r"(?:仅凭|只有|只凭)?(?:当前)?(?:单次|一次|单个时点的?|单一时点的?)(?:采样|快照|读数)")
PARAM = re.compile(r"(?<![A-Za-z0-9_])([a-z][a-z0-9_]{3,62})\s*=\s*([0-9][0-9.]*\s*(?:秒|毫秒|ms|s|min|MB|GB|kB)?)")
PARAM_GAP = re.compile(r"取值|参数值|设置值|配置值|当前值")
LEAD = re.compile(r"^((?:同时|另外|此外)?[，,]?\s*(?:也|还|仍|尚)?(?:尚未核实|还没核实|未核实|尚未确认|缺少|缺|尚缺|仍缺|还需要|需要|还差))")
_OPEN, _CLOSE = "（(「[", "）)」]"
MAX_TIMES = 4
REASON = "缺口里写的%s台账已有实测（%s），不再写成缺口"


def _measured(ledger: Any) -> List[Any]:
    return [it for it in ledger.items if it.id and it.kind == "measured" and it.confirmed]


def _split(text: str, seps: str) -> List[str]:
    """按不在括号里的分隔符切开,分隔符留在前一段末尾。"""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        if char in _OPEN:
            depth += 1
        elif char in _CLOSE:
            depth = max(depth - 1, 0)
        elif char in seps and depth == 0:
            parts.append(text[start:index + 1])
            start = index + 1
    if start < len(text):
        parts.append(text[start:])
    return parts


# 规则:(列举项文字, 台账) → None 不动;("", 依据) 删去;(新文字, 依据) 改写
Rule = Callable[[str, Any], Optional[Tuple[str, str]]]


def _platform(part: str, ledger: Any) -> Optional[Tuple[str, str]]:
    if not PLATFORM.search(part):
        return None
    rows = [it for it in _measured(ledger) if it.source.startswith("api:")]
    taken = " ".join("%s %s" % (it.summary, " ".join(it.objects)) for it in rows)
    named = re.findall(r"[A-Za-z][\w.-]{2,}", part)
    if not rows or any(name not in taken for name in named):      # 点名了台账平台记录里没有的对象:照旧是缺口
        return None
    return "", "平台侧记录:" + "、".join(it.id for it in rows[:3])


def _validity(part: str, ledger: Any) -> Optional[Tuple[str, str]]:
    if not VALIDITY.search(part):
        return None
    hit = invalid_reading(ledger)
    return ("", "索引有效性:%s 失效索引 %s" % hit) if hit else None


def invalid_reading(items_or_ledger: Any) -> Optional[Tuple[str, str]]:
    """(编号, 失效索引个数):健康检查等已取得的失效索引读数;没有时 None。"""
    items = items_or_ledger if isinstance(items_or_ledger, (list, tuple)) else _measured(items_or_ledger)
    for it in items:
        m = INVALID_READING.search(str(it.summary))
        if m and getattr(it, "kind", "measured") == "measured" and getattr(it, "confirmed", True):
            return it.id, m[1]
    return None


def _params(ledger: Any) -> dict:
    found = {}
    for it in _measured(ledger):
        if it.source != "env.profile" and it.category != "configuration":
            continue
        for name, value in PARAM.findall(str(it.summary)):
            found.setdefault(name, (value.strip(), it.id, "当前连接" if "当前连接" in it.summary else "库级"))
    return found


def _param(part: str, ledger: Any) -> Optional[Tuple[str, str]]:
    if not PARAM_GAP.search(part):
        return None
    for name, (value, eid, scope) in _params(ledger).items():
        if name not in part:
            continue
        tail = part[-1] if part[-1:] in "、，,。；;" else ""
        text = "%s%s 的%s取值已取得（%s=%s，%s）" % (_lead_word(part), name, scope, name, value, eid)
        if "会话级" in part and scope == "库级":
            text += "，会话级覆盖值还没核实"
        return text.strip() + tail, "%s 取值:%s" % (name, eid)
    return None


def _lead_word(part: str) -> str:
    m = re.match(r"^(同时|另外|此外)[，,]?", part.strip())
    return (m[1] + "，") if m else ""


def _times(ledger: Any) -> List[str]:
    stamps = sorted({it.ts.strip() for it in _measured(ledger) if it.ts and it.source != "env.profile"})
    days = {s[:10] for s in stamps}
    return [s[11:] if len(days) == 1 and len(s) > 11 else s for s in stamps]


def _single(part: str, ledger: Any) -> Optional[Tuple[str, str]]:
    m = SINGLE.search(part)
    times = _times(ledger) if m else []
    if not m or len(times) < 2:
        return None
    shown = "、".join(times[:MAX_TIMES]) + ("等" if len(times) > MAX_TIMES else "")
    text = part[:m.start()] + "这 %d 个时点的采样（%s）" % (len(times), shown) + part[m.end():]
    return text, "多个时点的采样:%s" % shown


RULES: Tuple[Rule, ...] = (_platform, _validity, _param, _single)


def audit_text(text: str, ledger: Any) -> Tuple[str, List[str]]:
    """(核对后的缺口文字, 依据列表)。没有改动时原文返回、依据为空。"""
    basis: List[str] = []
    out: List[str] = []
    for sentence in _split(str(text or ""), "。；;"):
        parts = _split(sentence, "、")
        kept: List[str] = []
        carry = ""
        for part in parts:
            hit = next((h for rule in RULES if (h := rule(part, ledger))), None)
            if hit is None:
                kept.append(_carry(carry, part) if carry else part)
                carry = ""
                continue
            new, why = hit
            basis.append(why)
            if new:
                kept.append(_carry(carry, new) if carry else new)
                carry = ""
            elif not kept:
                lead = LEAD.match(part.strip())
                carry = lead[1] if lead else carry
        out.append(_tidy("".join(kept), sentence))
    return ("".join(out).strip(), basis) if basis else (text, [])


def _carry(lead: str, part: str) -> str:
    return part if LEAD.match(part.strip()) else lead + part


def _tidy(text: str, original: str) -> str:
    """删项后去掉悬空的「、」,句末标点按原句补回。"""
    end = original[-1] if original[-1:] in "。；;" else ""
    body = text.rstrip("、，, ").rstrip("。；;")
    return (body + end) if body else ""


def _audited(field: str, text: str, ledger: Any, notes: list) -> str:
    new, basis = audit_text(text, ledger)
    if basis:
        ids = tuple(dict.fromkeys(re.findall(r"E\d+", "；".join(basis))))
        notes.append(Correction(field, text, new, REASON % ("、".join(b.split(":")[0] for b in basis),
                                                             "；".join(basis)), ids))
    return new


def apply(judgment: Any, ledger: Any, notes: list) -> Any:
    """核对潜在根因的 missing 与缺证三项里的缺口;更正追加进 notes。没有改动时原对象返回。"""
    roots = tuple(replace(rc, missing=_audited("root_causes[%d].missing" % i, rc.missing, ledger, notes))
                  if rc.missing else rc for i, rc in enumerate(judgment.root_causes))
    inc = judgment.inconclusive
    if inc is not None:
        inc = replace(inc, missing_evidence=_audited("inconclusive.missing_evidence", inc.missing_evidence, ledger, notes),
                      next_step=_audited("inconclusive.next_step", inc.next_step, ledger, notes))
    if roots == judgment.root_causes and inc == judgment.inconclusive:
        return judgment
    return replace(judgment, root_causes=roots, inconclusive=inc)


def validity_note(summary: str, item_id: str, items: Any) -> str:
    """外键列序核对行自带「可用性未核实」:台账里已有失效索引读数时改成读数本身(素材用)。"""
    if "可用性未核实" not in summary:
        return summary
    hit = invalid_reading([it for it in items if it.id != item_id])
    if not hit:
        return summary
    return summary.replace("可用性未核实", "失效索引 %s（%s，健康检查口径）" % (hit[1], hit[0]))
