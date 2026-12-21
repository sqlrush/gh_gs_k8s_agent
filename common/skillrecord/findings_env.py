"""gaussdb-vacuum / gaussdb-waitevent 的 --format json → 台账条目。

两个技能的 JSON 只有发现的信封(common.finding.findings_to_json:{skill, findings[, user_id]}),GRMP 脚本没登记
或是旧正文时另有 whitelist 段(common/grmp/stale.json_with)。发现逐条照抄(指标、数值、阈值、依据),不换算。
- vacuum:此刻的读数,口径取 checked_at(技能没给就写「检查时刻未给出」,不编)。对象从发现文字里认:
  依据开头的「schema.table：」、指标开头的「schema.table 估算膨胀」、「库 X 的冻结水位」、阻塞回收的
  会话 / 两阶段事务 / 复制槽;都认不出写「实例」。
- waitevent:WDR 快照窗口里的比例类发现,对象是实例(发现带 sql_id 的写 sql_id);JSON 不带窗口起止,
  口径写明以命令所给快照为准,ts 为空。
技能写明是估算(维度或指标里有「估算 / estimated」,如按行数 × 行宽估的膨胀)的发现记成 kind=inferred,不当实测。
没有发现记一条「发现 = 无」(白名单没对齐时不记 —— 查不了不是没有);whitelist 段记一条说明(kind=inferred)。
形状不对(不是 dict、没有 findings 列表)抛 RecordError,不猜。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

from .base import INSTANCE, RecordError, Scope, finding_item, item, now_scope, truncate

VACUUM_SKILL = "gaussdb-vacuum"
WAITEVENT_SKILL = "gaussdb-waitevent"
INFERRED = "inferred"
NONE_METRIC, NONE_VALUE = "发现", "无"
WHITELIST_CATEGORY = "GRMP 脚本白名单"
WHITELIST_METRIC = "不可用"
MAX_SCRIPTS = 6
FIX_CHARS = 120
WAITEVENT_SCOPE = Scope("最近的 WDR 快照窗口（技能 JSON 未带起止时刻，以命令所给快照为准）")

_NAME = r"[^\s：:，,、()（）]+\.[^\s：:，,、()（）]+"
_TABLE_HEAD = re.compile(r"^\s*(%s)：" % _NAME)                 # 依据开头「schema.table：」
_TABLE_METRIC = re.compile(r"^\s*(%s)\s" % _NAME)               # 指标开头「schema.table 估算膨胀」
_DATABASE = re.compile(r"^\s*库\s+(\S+)\s+的")                   # 「库 X 的冻结水位」
_HOLDERS = re.compile(r"(会话|两阶段事务|复制槽)\s*([0-9A-Za-z_][0-9A-Za-z_.$-]*)")
_ESTIMATED = re.compile(r"估算|estimated", re.I)


@dataclass(frozen=True)
class _Rules:
    skill: str
    category: str                                   # 「发现 = 无」与白名单说明那一条的类别
    scope_of: Callable[[Mapping[str, Any]], Scope]
    named: Callable[[Mapping[str, Any]], List[str]] = lambda f: []


def _unique(names) -> List[str]:
    out: List[str] = []
    for n in names:
        out += [n] if n not in out else []
    return out


def vacuum_objects(f: Mapping[str, Any]) -> List[str]:
    """一条回收类发现点名的对象:表 → 库 → 挡着回收的会话 / 两阶段事务 / 复制槽;认不出返回空(记「实例」)。"""
    evidence, metric = str(f.get("evidence") or ""), str(f.get("metric") or "")
    for pattern, text in ((_TABLE_HEAD, evidence), (_TABLE_METRIC, metric)):
        m = pattern.match(text)
        if m:
            return [m.group(1)]
    m = _DATABASE.match(metric)
    if m:
        return ["库 %s" % m.group(1)]
    return _unique("%s %s" % (kind, ident.rstrip(".")) for kind, ident in _HOLDERS.findall(evidence))


_RULES: Dict[str, _Rules] = {
    VACUUM_SKILL: _Rules(VACUUM_SKILL, "回收与膨胀", lambda p: now_scope(str(p.get("checked_at") or "")),
                         vacuum_objects),
    WAITEVENT_SKILL: _Rules(WAITEVENT_SKILL, "等待事件与时间模型", lambda p: WAITEVENT_SCOPE),
}


def _findings(skill: str, payload: Any) -> List[Mapping[str, Any]]:
    if not isinstance(payload, Mapping):
        raise RecordError("%s 的输出不是 --format json 的形状(期望 dict)" % skill)
    found = payload.get("findings")
    if not isinstance(found, list):
        raise RecordError("%s 的输出里没有 findings 列表" % skill)
    return [f for f in found if isinstance(f, Mapping)]


def _finding(f: Mapping[str, Any], rules: _Rules, scope: Scope) -> Dict[str, Any]:
    raw = finding_item(f, scope, rules.skill, named=rules.named(f))
    estimated = _ESTIMATED.search("%s %s" % (f.get("dimension") or "", f.get("metric") or ""))
    return dict(raw, kind=INFERRED) if estimated else raw


def _whitelist_item(payload: Mapping[str, Any], rules: _Rules, scope: Scope) -> Optional[Dict[str, Any]]:
    wl = payload.get("whitelist")
    entries = [x for x in (wl.get("items") or []) if isinstance(x, Mapping)] if isinstance(wl, Mapping) else []
    if not entries:
        return None
    scripts = ["%s（%s）" % (x.get("script") or "?", x.get("kind") or "?") for x in entries]
    value = "、".join(scripts[:MAX_SCRIPTS]) + (" 等" if len(scripts) > MAX_SCRIPTS else "")
    fix = truncate(wl.get("fix"), FIX_CHARS)
    summary = "%s，%s：%s 的 %s = %s（这些脚本没登记或是旧正文，相关读数查不了，查不了不是没有%s）" % (
        scope.label, WHITELIST_CATEGORY, INSTANCE, WHITELIST_METRIC, value, "；" + fix if fix else "")
    return item(rules.skill, WHITELIST_CATEGORY, WHITELIST_METRIC, value, [INSTANCE], scope, summary, kind=INFERRED)


def _none_item(rules: _Rules, scope: Scope) -> Dict[str, Any]:
    summary = "%s，%s：%s 的 %s = %s（技能没有命中任何判定规则）" % (
        scope.label, rules.category, INSTANCE, NONE_METRIC, NONE_VALUE)
    return item(rules.skill, rules.category, NONE_METRIC, NONE_VALUE, [INSTANCE], scope, summary)


def _envelope(rules: _Rules, payload: Any) -> List[Dict[str, Any]]:
    found = _findings(rules.skill, payload)
    scope = rules.scope_of(payload)
    wl = _whitelist_item(payload, rules, scope)
    tail = [wl] if wl else ([] if found else [_none_item(rules, scope)])
    return [_finding(f, rules, scope) for f in found] + tail


def convert_for(skill: str, payload: Any) -> List[Dict[str, Any]]:
    rules = _RULES.get(skill)
    if rules is None:
        raise RecordError("不认识的技能 %s(这里只转:%s)" % (skill, "、".join(sorted(_RULES))))
    return _envelope(rules, payload)


def envelope_items(skill: str, category: str, payload: Any,
                   scope_of: Callable[[Mapping[str, Any]], Scope]) -> List[Dict[str, Any]]:
    """别的技能的 JSON 里同样有发现信封时(gaussdb-config)共用这套规则:发现逐条照抄,没有发现记「发现 = 无」,
    白名单没对齐记一条说明。category 是「发现 = 无」与白名单说明那一条的类别。"""
    return _envelope(_Rules(skill, category, scope_of), payload)


def convert_vacuum(payload: Any) -> List[Dict[str, Any]]:
    return convert_for(VACUUM_SKILL, payload)


def convert_waitevent(payload: Any) -> List[Dict[str, Any]]:
    return convert_for(WAITEVENT_SKILL, payload)
