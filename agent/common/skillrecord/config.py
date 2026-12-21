"""gaussdb-config 的 --format json → 台账条目(v1.7.2)。

JSON 是发现的信封(common.finding.findings_to_json:{skill, findings}),另有 db_role_overrides(库级 / 用户级参数覆盖;
取不到时是 {unavailable: 原因}),带 --show 时有 shown(点名参数的现值),白名单没对齐时有 whitelist 段。
- 发现:与 vacuum / waitevent 同一套(findings_env.envelope_items):逐条照抄,没有发现记「发现 = 无」,
  白名单没对齐记一条说明(kind=inferred)。
- 点名参数(shown):每个一条,值照原样带单位,摘要里另写归一后的读法、是否改过默认值、生效方式与取值来源;
  这个实例上没有的记「本实例没有这个参数」;口令类取值技能已隐去,照记隐去。不做判定。
- 覆盖:记一条条数(没有覆盖记 0);逐条(作用范围、参数、覆盖值)是逐行明细,--dims 点名「库级 / 用户级参数覆盖」才记;
  取不到记一条「不可用」说明(只作背景:查不了不是没有)。
时间口径:技能 JSON 不带检查时刻,写「此刻（检查时刻未给出）」。形状不对(不是 dict、没有 findings 列表)抛 RecordError。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from .base import DETAIL_ROW_LIMIT, INSTANCE, RecordError, Scope, as_detail, is_blank, item, now_scope, truncate
from .findings_env import envelope_items

SKILL = "gaussdb-config"
FINDING_CATEGORY = "参数体检"
SHOWN_CATEGORY = "参数现值"
OVERRIDE_CATEGORY = "库级 / 用户级参数覆盖"
VALUE_METRIC = "现值"
COUNT_METRIC = "覆盖条数"
UNAVAILABLE = "不可用"
MISSING_VALUE = "本实例没有这个参数"
NOTE_CHARS = 120
HUMAN_BLANK = "-"


def _scope(_payload: Mapping[str, Any]) -> Scope:
    return now_scope("")


def _shown_item(entry: Mapping[str, Any], scope: Scope) -> Dict[str, Any]:
    name = str(entry.get("name") or "").strip()
    if entry.get("missing"):
        summary = "%s，%s：%s 的 %s = %s" % (scope.label, SHOWN_CATEGORY, name, VALUE_METRIC, MISSING_VALUE)
        return item(SKILL, SHOWN_CATEGORY, VALUE_METRIC, MISSING_VALUE, [name], scope, summary)
    value = "%s%s" % (entry.get("setting") if entry.get("setting") is not None else "", entry.get("unit") or "")
    human = str(entry.get("human") or "").strip()
    bits = (["归一后 %s" % human] if human and human != HUMAN_BLANK else [])
    bits += ["改过默认值：%s" % ("是" if entry.get("changed_from_default") else "否")]
    bits += ["生效方式：%s" % entry["apply"]] if not is_blank(entry.get("apply")) else []
    bits += ["取值来源：%s" % entry["source"]] if not is_blank(entry.get("source")) else []
    summary = "%s，%s：%s 的 %s = %s（%s）" % (scope.label, SHOWN_CATEGORY, name, VALUE_METRIC, value or "（空）",
                                          "；".join(bits))
    return item(SKILL, SHOWN_CATEGORY, VALUE_METRIC, value, [name], scope, summary)


def shown_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    shown = payload.get("shown")
    if shown is None:
        return []
    if not isinstance(shown, list):
        raise RecordError("%s 的输出里 shown 不是列表" % SKILL)
    return [_shown_item(e, scope) for e in shown if isinstance(e, Mapping) and str(e.get("name") or "").strip()]


def _override_item(o: Mapping[str, Any], scope: Scope) -> Dict[str, Any]:
    param, value = str(o.get("param") or ""), o.get("value")
    where = str(o.get("scope") or "").strip()
    objects = [param] + [str(o[k]) for k in ("db", "role") if not is_blank(o.get(k))]
    summary = "%s，%s：%s 的 %s = %s%s" % (scope.label, OVERRIDE_CATEGORY, where or "（作用范围未给出）", param, value,
                                       "（类别 %s）" % o["kind"] if not is_blank(o.get("kind")) else "")
    return item(SKILL, OVERRIDE_CATEGORY, param, value, objects, scope, summary)


def override_items(payload: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    block = payload.get("db_role_overrides")
    if not isinstance(block, Mapping):
        return []
    if not is_blank(block.get("unavailable")):
        note = truncate(block.get("unavailable"), NOTE_CHARS)
        summary = "%s，%s：%s（这部分这次没查，不等于没有覆盖）" % (scope.label, OVERRIDE_CATEGORY, note)
        return [item(SKILL, OVERRIDE_CATEGORY, UNAVAILABLE, note, [INSTANCE], scope, summary)]
    rows = [o for o in block.get("items") or [] if isinstance(o, Mapping)]
    summary = "%s，%s：%s = %d%s" % (scope.label, OVERRIDE_CATEGORY, COUNT_METRIC, len(rows),
                                    "" if rows else "（各库、各用户新建的连接用的都是实例级值）")
    count = item(SKILL, OVERRIDE_CATEGORY, COUNT_METRIC, len(rows), [INSTANCE], scope, summary)
    return [count] + as_detail(_override_item(o, scope) for o in rows[:DETAIL_ROW_LIMIT])


def convert(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, Mapping):
        raise RecordError("%s 的输出不是 --format json 的形状(期望 dict)" % SKILL)
    scope = _scope(payload)
    return [*shown_items(payload, scope), *envelope_items(SKILL, FINDING_CATEGORY, payload, _scope),
            *override_items(payload, scope)]
