"""核对判断里的数字与对象(从 grounding.py 拆出,v1.7.0):数字要在所引实测里找到同口径的读数,锁等待时长要有计时依据。

grounding.py 用模块级 __getattr__ 转发这里的名字,原来的 `grounding.ungrounded_number` 等写法照旧可用。
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Mapping

from ..kb.text import normalize
from ..triage.lock_chain import estimated_lock_seconds
from . import paramchange
from .grounding import (_AMOUNT, _DURATION, _KB_CODE, _NUMBER, _REFERENCE, _amount, _missing_mechanism, _named_facts,
                        entries, item_text, mentions, root_ids, strings)


def _metric_amounts(it):
    metric = it.metric.lower()
    if metric.endswith("_ms_per_s"):
        unit = "毫秒/秒"
    elif "pct" in metric or "ratio" in metric:
        unit = "%"
    elif metric.endswith(("_ms", "_sec", "_s", "_seconds", "_bytes")):
        unit = {"ms": "ms", "sec": "s", "s": "s", "seconds": "s", "bytes": "b"}[metric.rsplit("_", 1)[1]]
    elif re.search(r"rows|tup", metric):
        unit = "行"
    elif "pages" in metric:
        unit = "页"
    elif "calls" in metric:
        unit = "次"
    elif re.search(r"waiter|count|sessions|locks", metric):
        unit = "个"
    else:
        return set()
    return {_amount(n, unit) for n in (it.value, it.baseline) if isinstance(n, (int, float))}


def _query_cap_in_context(before, number, rows):
    """只认所引原语句的行数上限，不能用 LIMIT 证明实际行数。"""
    clause = re.split(r"[，,。；;]", before)[-1]
    if re.search(r"实际|实测|返回|回滚|影响|扫描了|命中了", clause):
        return False
    if not re.search(r"(?:取前|再取|最多取|至多取|取\s*[a-z_][\w.]*\s*(?:最大|最小)的)\s*$", clause):
        return False
    for item in rows:
        if item.source != "sqltune.plan":
            continue
        statement, separator, _ = item.summary.partition("。")
        if not separator or not statement.startswith("本次语句 ") or re.search(r"--|/\*|\$[\w]*\$", statement):
            continue
        limit = re.search(r"\blimit\s+(\d+)\s*;?\s*$", statement, re.I)
        if limit and Decimal(limit[1]) == number:
            return True
    return False


def ungrounded_number(text, rows, context=""):
    """先核单位，再核其余数字。台账编号、时间戳不能冒充等待者数或贡献率。"""
    facts = normalize(" ".join([*(item_text(it) for it in rows), context]))
    text = normalize(_KB_CODE.sub("", _REFERENCE.sub("", text)))
    amounts = {_amount(*m.groups()) for m in _AMOUNT.finditer(facts)}
    for it in rows:
        amounts.update(_metric_amounts(it))
        amounts.update(paramchange.amounts(it))      # 参数变更记录:65536 kB 与 64MB 同一个量
    for m in _AMOUNT.finditer(text):
        kind, value = _amount(*m.groups())
        if (kind, value) in amounts:
            continue
        if kind == "时间" and any(hit.start(1) == m.start(1) and _supported_wait(hit, text, rows)
                                for hit in _WAIT_DURATION.finditer(text)):
            continue
        if kind in ("行", "条") and _query_cap_in_context(text[:m.start()], value, rows):
            continue
        if kind == "%" and re.search(r"(?:约|大致|大概)\s*$", text[:m.start()]):
            half_unit = Decimal(5).scaleb(value.as_tuple().exponent - 1)
            if any(k == kind and abs(n - value) <= half_unit for k, n in amounts):
                continue
        return m.group()
    rest = _AMOUNT.sub("", text)
    numbers = {Decimal(x.replace(",", "")) for x in _NUMBER.findall(facts)}
    return next((n for n in _NUMBER.findall(rest) if Decimal(n.replace(",", "")) not in numbers), "")


def _kb_context(ids, ledger, catalog):
    """只取条目正文，检索得分、案例编号及日期不能充当阈值。"""
    records = [record for group in ledger.kb_hits.values() for record in group
               if isinstance(record, Mapping) and record.get("id") in ids]
    if catalog:
        for rid in filter(None, ids):
            entry = catalog.find(rid)
            if entry:
                records.append({**entry.meta, "title": entry.title, "summary": entry.summary})
    fields = ("title", "summary", "rule", "sections", "distinguishing_evidence", "action_conditions", "action", "anti_patterns")
    return " ".join(s for row in records for k in fields for _, s in strings(row.get(k)))


_WAIT_DURATION = re.compile(
    r"(?:等锁|锁等待|等(?:待)?(?:这把|该|同一把)?(?:行锁|表锁|锁)|(?:已被|被)(?:阻塞|挡住|挡)|排队|已等待)"
    r"(?:已持续|已达|长达|了|耗时|时间为|时长为?|持续)?"
    r"\s*(?:大约|约)?\s*(\d+(?:\.\d+)?)\s*(毫秒|分钟|小时|秒|ms|s)(?![A-Za-z])", re.I)


def _wait_times(items):
    amounts = set()
    for item in items:
        metric = re.fullmatch(r"(?:lock_)?wait_(ms|s|seconds)", item.metric, re.I)
        if metric and isinstance(item.value, (int, float)):
            amounts.add(_amount(item.value, "ms" if metric[1].lower() == "ms" else "s"))
        # SQL 内的字面文字不能当作数据库计时。
        for hit in _WAIT_DURATION.finditer(item.summary.partition("，持锁方语句")[0]):
            amounts.add(_amount(*hit.groups()))
    return amounts


def _supported_wait(hit, text, rows):
    measured = _wait_times(rows)
    number, unit = hit.groups()
    wanted = _amount(number, unit)
    candidates = measured
    if not measured:
        if re.search(r"实际|实测|精确|整整|准确", text[:hit.end()]):
            return False
        samples = [(r, s) for r in rows if r.source == "triage.lock_chain" and r.metric == "root_waiters"
                   for s in r.waiter_statements]
        if len(samples) != 1:
            samples = [(r, s) for r, s in samples if any(mentions(text, value) for value in
                       (s.get("app"), s.get("sessionid")) if value)]
        if len(samples) != 1:
            return False
        age = estimated_lock_seconds(*samples[0])
        candidates = {_amount(age, "s")} if age is not None else set()
    if wanted in candidates:
        return True
    if "约" not in hit.group():
        return False
    half_unit = Decimal(5).scaleb(Decimal(number).as_tuple().exponent - 1) * _DURATION[unit.lower()]
    return any(wanted[1] - half_unit <= value < wanted[1] + half_unit for _, value in candidates)


def sampled_wait_clause(text, rows):
    """允许将实测锁等待边口语化；句内其他主张仍逐项按原有证据校验。"""
    hit = _WAIT_DURATION.search(text)
    if not hit or hit.end() != len(text):
        return False
    subject = text[:hit.start()]
    return (bool(re.fullmatch(r"(?:该|这条|该条|同一个)?(?:等待方(?:的)?(?:语句|更新|会话)?|更新|语句)?(?:已经|已|正在)?", subject))
            and _supported_wait(hit, text, rows))


def _root_claim_errors(root, ledger, common):
    ids = root_ids(root)
    values = (root.title, root.impact, root.app_view, root.db_mechanism, root.mechanism, *root.evidence_points)
    direct = entries(ids, ledger)
    for value in values:
        for hit in _WAIT_DURATION.finditer(value):
            if not _supported_wait(hit, value, direct):
                yield "root_causes", "gate2.unsupported_number", "所引记录没有测得该锁等待时长"
        foreign = _named_facts(value, direct, common)
        if foreign:
            yield "root_causes", "gate2.unsupported_object", f"所引实测记录没有涉及对象 {foreign}"
    yield from _check_numbers(values, "root_causes", direct, common)


def claim_errors(judgment, ledger, catalog):
    common = " ".join([ledger.env_summary, *map(str, ledger.eval_window.values())])
    adoption = judgment.kb_adoption
    kb_ids = set(adoption.adopted_rule_ids + adoption.matched_ids())
    roots = judgment.confirmed_root_causes()
    used = set()
    for root in roots:
        used.update(root_ids(root))
        yield from _root_claim_errors(root, ledger, common)
    secondary = judgment.secondary_cause
    if secondary and secondary.contribution_pct is not None:
        measured = entries(secondary.evidence_ids + secondary.confirm_check.magnitude_ids, ledger)
        if not any(it.contribution_pct == secondary.contribution_pct for it in measured):
            yield "secondary_cause.contribution_pct", "gate2.unsupported_number", "附加根因的贡献率没有实测依据"
    for act in judgment.actions:
        ids = set(act.evidence_ids)
        for root in roots:
            if root.id == act.root_cause_id:
                ids.update(root_ids(root))
        used.update(ids)
        target = re.sub(r"(?<!已经)(?<!已)(?:应当?|预期|目标是)?(?:降为|降至|回到|归于)\s*0\s*(?:个|条)?",
                        "回到目标", act.verify)
        values = (act.text, act.why, target, act.risk_reason, act.rollback, *act.kb_conditions)
        if act.risk:
            values += tuple(s for key, s in strings(act.risk.to_dict()) if key != "est_duration")
        advice_context = common + " " + _kb_context(kb_ids | {act.kb_ref_id}, ledger, catalog)
        yield from _check_numbers(values, "actions", entries(ids, ledger), advice_context)
    for issue in judgment.health_issues:
        yield from _check_numbers((issue.title, issue.impact, issue.action), "health_issues",
                                  entries(issue.evidence_ids, ledger), common)
    rest = [judgment.data_interpretation, judgment.mechanism_notes,
            re.sub(r"(?:大约|约需|预计|约)\s*\d+(?:\.\d+)?\s*(?:分钟|秒)", "", judgment.followup_prompt)]
    for part in (judgment.db_normal, judgment.inconclusive, *judgment.observations):
        if part:
            rest.extend(text for _, text in strings(part.to_dict()))
    if not roots:
        used.update(ledger.measured_confirmed_ids())
    rows = entries(used, ledger)
    case_ids = kb_ids | {row["id"] for row in ledger.kb_hits.get("precedents", ()) if isinstance(row, Mapping) and row.get("id")}
    kb_notes = (adoption.precedent_note, adoption.not_adopted_reason, adoption.defect_verdict)
    yield from _check_numbers(kb_notes, "kb_adoption", rows + entries(adoption.rejected_precedent_evidence_ids, ledger),
                              common + " " + _kb_context(case_ids, ledger, catalog))
    if roots:
        for text in rest:
            foreign = _named_facts(text, rows) or _missing_mechanism(text, rows)
            if foreign:
                yield "judgment", "gate2.unsupported_object", f"补充解读超出已确证根因的证据范围：{foreign}"
    yield from _check_numbers(rest, "judgment", rows, common)


def _check_numbers(values, field, rows, context):
    for value in filter(None, values):
        number = ungrounded_number(value, rows, context)
        if number:
            yield field, "gate2.unsupported_number", f"在所引证据中找不到同口径的数字 {number}"
            return
