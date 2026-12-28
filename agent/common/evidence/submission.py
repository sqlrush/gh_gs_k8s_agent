"""提交入口：先核实模型所选根因、动作和知识依据，再从台账整理可写事实。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Mapping, Optional

from .. import guc_policy
from ..kb.catalog import Catalog

from ..triage.candidates import candidate_causes
from . import (action_fields, action_policy, close_salvage, condition_fields, defect_claim, gap_audit, grounding, health_disposal, kb_policy,
               param_rollback, platform_action, proof_fill)
from .corrections import Correction, detachable_asides, normalize_material
from .gate import (GateResult, GateViolation, MAX_RETRIES, _SYS_SQL_RE, _check_action_parameters,
                   _extract_env_version, _today_str, validate)
from .ledger import EvidenceLedger
from .schema import (MAX_POTENTIAL_CAUSES, ROOTED_STATUSES, ActionItem, StructuredJudgment, VALID_OWNERS,
                     VALID_PRIORITIES, VALID_STATUSES)


@dataclass(frozen=True)
class Submission:
    judgment: StructuredJudgment
    result: GateResult
    corrections: tuple
    ledger: Optional[EvidenceLedger] = None
    catalog: Optional[Catalog] = None


def _note(field, old, new, reason, ids=()):
    def text(value):
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return Correction(field, text(old), text(new), reason, tuple(ids))


def _records(value):
    if isinstance(value, Mapping):
        return [value]
    return value if isinstance(value, (tuple, list)) else []


def _expand(raw, ledger, changes, errors):
    groups = {c["candidate_id"]: c for c in candidate_causes(ledger.items, query_text=ledger.query_text,
                                                             eval_window=ledger.eval_window, topics=ledger.topics)}
    for field in ("root_causes", "root_cause"):
        singles = field == "root_cause"
        records = []
        source = raw.get(field)
        for i, value in enumerate([source] if isinstance(source, str) else _records(source)):
            root = {"candidate_id": value} if isinstance(value, str) else dict(value) if isinstance(value, Mapping) else {}
            key = root.get("candidate_id")
            if key:
                path = field if singles else f"{field}[{i}]"
                group = groups.get(str(key))
                ids = root.get("evidence_ids")
                explicit = list(ids) if isinstance(ids, (list, tuple)) else [ids]
                if group is None or ("evidence_ids" in root and key not in explicit):
                    errors.append(GateViolation(path + ".candidate_id", "gate2.measured_only",
                                                "所选候选没有对应的已确证证据组"))
                else:
                    for k in ("title", "primary_object", "evidence_ids", "confirm_check"):
                        if k not in root:
                            root[k] = group[k]
                            changes.append(_note(path + "." + k, "", root[k], "取所选候选的实测证据组", group["evidence_ids"]))
            records.append(root)
        if field in raw:
            raw[field] = (records[0] if records else None) if singles else records
    return raw


def _shape(raw, changes):
    """可辨认的 JSON 容器和枚举作格式修正，原始字符串绝不会作为实测来源。"""
    data = dict(raw)
    for key in ("actions", "health_issues", "observations", "followups"):
        if key in data and not isinstance(data[key], list):
            value = _records(data[key])
            changes.append(_note(key, data[key], value, "规范列表格式"))
            data[key] = value
    if isinstance(data.get("actions"), list):
        data["actions"] = list(data["actions"])
    if str(data.get("status") or "").strip().lower() not in VALID_STATUSES:
        if data.get("status"):
            inferred = "inconclusive"
        else:
            inferred = ("confirmed" if data.get("root_causes") or data.get("root_cause") or data.get("secondary_cause")
                        else "issues_found" if data.get("health_issues") else "db_normal" if data.get("db_normal") else "inconclusive")
        changes.append(_note("status", data.get("status"), inferred, "旧格式根据已选结论读取，无法识别的状态按缺证收口"))
        data["status"] = inferred
    _trim_potential(data, changes)
    data = condition_fields.nest_all(data, _note, changes)      # 确证条件写在根因顶层时移进 confirm_check(v1.7.7 P3)
    for i, record in enumerate(data.get("actions") or ()):
        if not isinstance(record, Mapping):
            changes.append(_note(f"actions[{i}]", record, "", "无法辨认处置内容"))
            continue
        # 正文、优先级、风险、执行方、审批写在别的字段名下时读成 ActionItem 认的字段(得到新 dict)
        act, renamed = action_fields.normalize(record, f"actions[{i}]")
        changes.extend(_note(*n) for n in renamed)
        data["actions"][i] = act
        for key, valid, normalize in (("priority", VALID_PRIORITIES, str.upper), ("owner", VALID_OWNERS, str.lower)):
            if act.get(key) and normalize(str(act[key]).strip()) not in valid:
                changes.append(_note(f"actions[{i}].{key}", act[key], "", "未采用无法识别的处置字段"))
                del act[key]
    return data


def _trim_potential(data, changes):
    """潜在根因最多 3 个(按提交顺序即可能性排序):多出的连同只挂在它们身上的处置一起不采用。"""
    roots = data.get("root_causes")
    if str(data.get("status") or "").strip().lower() != "potential" or not isinstance(roots, list):
        return
    if len(roots) <= MAX_POTENTIAL_CAUSES:
        return
    dropped = roots[MAX_POTENTIAL_CAUSES:]
    ids = {str(r.get("id") or "").strip() or f"RC{MAX_POTENTIAL_CAUSES + i + 1}"
           for i, r in enumerate(dropped) if isinstance(r, Mapping)}
    data["root_causes"] = roots[:MAX_POTENTIAL_CAUSES]
    data.pop("root_cause", None)
    changes.append(_note("root_causes", dropped, "", "潜在根因最多 %d 个，只保留排在前面的" % MAX_POTENTIAL_CAUSES))
    kept = []
    for i, act in enumerate(data.get("actions") or ()):
        if isinstance(act, Mapping) and str(act.get("root_cause_id") or "").strip() in ids:
            changes.append(_note(f"actions[{i}]", act, "", "所挂的潜在根因未保留"))
            continue
        kept.append(act)
    if "actions" in data:
        data["actions"] = kept


_SOFT_RULES = {
    "gate1.app_view", "gate1.db_mechanism", "gate1.db_normal_summary", "gate1.inconclusive_fields",
    "gate1.inconclusive_one_step", "gate1.diag_no_unrelated_observations", "gate1.observations_cap",
    "gate2.unsupported_number", "gate3.priority",
    "gate3.no_env_fact_in_high", "gate4.precedent_note",
}


def _hard(v, j):
    if v.rule in _SOFT_RULES:
        return False
    if v.rule == "gate3.action_elements":
        return v.field.endswith(".manual")  # 显式要求自动执行属于安全问题
    if v.rule == "gate1.placeholder":
        return v.field.startswith(("actions", "root_cause", "secondary_cause", "health_issues"))
    if v.rule == "gate1.missing_root":
        return not j.confirmed_root_causes()
    if v.rule == "gate1.issue_fields":
        return any(_SYS_SQL_RE.search(h.action) for h in j.health_issues)
    if v.rule == "gate2.unsupported_object":
        # 在详情中提到未证实的对象可舍弃；把它说成另一原因要退回。
        match = re.search(r"(?:范围：|涉及对象 )(.+)$", v.message)
        suspect = match[1] if match else ""
        fields = [j.mechanism_notes, j.data_interpretation]
        for root in j.confirmed_root_causes():
            if suspect and grounding.mentions(root.title + " " + root.primary_object, suspect):
                return True
            fields += [root.db_mechanism, root.mechanism, root.app_view, root.impact, *root.evidence_points]
        return bool(suspect and any(grounding.mentions(s, suspect) and _ASSERTS_CAUSE.search(s) for s in fields))
    return True


_ASSERTS_CAUSE = re.compile(r"根因|原因|导致|引起|造成|致使|因此|源于|归因|由.{1,24}引发")


def _root_for_candidate(row, roots, root_id=""):
    eid = row["cause_candidate_id"]
    matched = [r for r in roots if (not root_id or r.id == root_id)
               and (not r.candidate_id or r.candidate_id == eid)
               and eid in r.evidence_ids and eid in r.confirm_check.chain_closed_ids]
    return matched[0] if len(matched) == 1 else None


def _from_candidate(row, root):
    return replace(ActionItem.from_dict(row["action"]), candidate_id=row["candidate_id"], root_cause_id=root.id)


def _candidate_note(act, note, index, ledger, changes, errors, context):
    if not note:
        return act
    field = f"actions[{index}].note"
    if _SYS_SQL_RE.search(note):
        errors.append(GateViolation(field, "gate3.no_sys_sql", "处置说明包含系统 SQL 或内部函数"))
    if any(eid not in ledger.by_id() for eid in grounding._REFERENCE.findall(note)):
        errors.append(GateViolation(field, "gate5.fake_evidence", "处置说明引用了不存在的证据编号"))
    # 把说明和既定做法一并核对。单独的理由或观察说明无须再次描述一种操作。
    stated = replace(act, text=act.text + "。" + note)
    operations = action_policy.advice_operations(stated)
    if guc_policy.recommendations(note):
        _check_action_parameters(index, replace(act, text=note), context["catalog"], ledger,
                                 _extract_env_version(context["env_profile"]), _today_str(), errors)
    stated_owner = re.search(r"(?:执行人(?:为|是|[：:])|由)\s*(DBA|应用侧)\s*(?:[。,.，]|负责|执行|操作|$)", note, re.I)
    target = re.search(r"(?:目标(?:会话|对象)?(?:应?为|是|[：:]))\s*(?:pid\s*[=:]?\s*)?(\d+)", note, re.I)
    removed = bool(stated_owner and stated_owner[1].lower() != act.executor.lower()
                   or target and action_policy.session_id(act.target) != target[1])
    if removed:
        changes.append(_note(field, note, "", "说明与候选的执行人或目标矛盾", act.evidence_ids))
    for _, rule, reason in action_policy.field_errors(stated):
        if rule == "gate3.action_approval" or "结束会话" in operations:
            errors.append(GateViolation(field, rule, reason))
        else:
            changes.append(_note(field, note, "", reason, act.evidence_ids))
            removed = True
    return act if removed else replace(act, note=note)


def _resolve_actions(j, ledger, records, pool, changes, errors, context):
    roots = j.confirmed_root_causes() if j.status in ROOTED_STATUSES else ()
    actions = []
    notes = []
    for i, (act, raw) in enumerate(zip(j.actions, records)):
        field = f"actions[{i}]"
        if act.root_cause_id and act.root_cause_id not in {r.id for r in roots}:
            errors.append(GateViolation(field + ".root_cause_id", "gate3.action_unlinked_root", "所选根因编号不存在"))
        if "candidate_id" not in raw:
            actions.append(act)
            continue
        if any(eid not in ledger.by_id() for eid in act.evidence_ids):
            errors.append(GateViolation(field + ".evidence_ids", "gate5.fake_evidence", "处置引用了不存在的实测编号"))
        if act.kb_ref_id and not any(kb_policy.resolve_reference(act.kb_ref_id, ledger, context["catalog"])):
            errors.append(GateViolation(field + ".kb_ref_id", "gate5.fake_kb_ref", "处置引用了不存在的知识编号"))
        row = pool.get(act.candidate_id)
        if not row:
            errors.append(GateViolation(field + ".candidate_id", "gate5.fake_action_candidate", "本次台账没有该候选处置编号"))
            continue
        root = _root_for_candidate(row, roots, act.root_cause_id)
        if not root:
            changes.append(_note(field, raw, "", "候选处置的直接证据与所选根因不符"))
            continue
        chosen = _from_candidate(row, root)
        supplied = {k: v for k, v in raw.items() if k not in ("candidate_id", "note", "root_cause_id")
                    and v != chosen.to_dict().get(k)}
        if supplied:
            changes.append(_note(field, supplied, "", "采用本次台账的候选字段", chosen.evidence_ids))
        if act.note:
            notes.append((len(actions), act.note))
        actions.append(_candidate_note(chosen, act.note, i, ledger, changes, errors, context))
    resolved = replace(j, actions=tuple(actions))
    for i, note in notes:
        stated = list(actions)
        stated[i] = replace(stated[i], text=stated[i].text + "。" + note)
        violations = kb_policy.adoption_errors(ledger, replace(j, actions=tuple(stated)), context["catalog"],
                                               _extract_env_version(context["env_profile"]), _today_str())
        errors.extend(GateViolation(*v) for v in violations if v[0].startswith(f"actions[{i}]")
                      and v[1] in ("gate4.rule_conflict", "gate4.anti_pattern"))
    return resolved


def _link_case_evidence(j, ledger, catalog, changes):
    """已选根因带有直接区分记录时，补上反证引用；明示的其他证据和知识编号仍须逐项过门。"""
    from ..triage.knowledge import lock_comparisons

    kb = j.kb_adoption
    roots = j.confirmed_root_causes()
    if (j.status != "confirmed" or len(roots) != 1 or not roots[0].candidate_id
            or kb.rejected_precedent_evidence_ids or kb.adopted_precedent_ids
            or any(not a.candidate_id or a.kind != "应用侧处理" or a.note for a in j.actions)):
        return j
    measured = grounding.entries(roots[0].confirm_check.chain_closed_ids, ledger)
    matches = lock_comparisons(measured, ledger.kb_hits.get("precedents", ()), ledger, catalog)
    if not matches:
        return j
    source = kb_policy.canonical_id(kb.precedent_id, ledger, catalog, "precedents") if kb.precedent_id else ""
    if kb.precedent_id and source not in {m["case_id"] for m in matches}:
        return j
    ids = tuple(dict.fromkeys(m["evidence_id"] for m in matches))
    reason = matches[0]["observed"]
    rules = set()
    for rid in kb.adopted_rule_ids:
        entry, hit = kb_policy.resolve_reference(rid, ledger, catalog, "rules")
        row = kb_policy._source(hit or {"id": entry.id}, catalog) if entry or hit else {}
        if row and kb_policy._refuted(row, measured, reason, measured):
            rules.add(rid)
    linked = replace(kb, precedent_matched=False, precedent_note="", not_adopted_reason=reason,
                     rejected_precedent_evidence_ids=ids, adopted_rule_ids=tuple(r for r in kb.adopted_rule_ids if r not in rules))
    changes.append(_note("kb_adoption", kb.to_dict(), linked.to_dict(), "采用所选阻塞源的实测状态对照先例", ids))
    return replace(j, kb_adoption=linked)


def _safety(j):
    """原提交中的操作要素一并核验，不能通过替换正文后绕过红线。"""
    for i, act in enumerate(j.actions):
        for key in ("why", "verify", "rollback", "risk_reason"):
            if _SYS_SQL_RE.search(getattr(act, key)):
                yield GateViolation(f"actions[{i}].{key}", "gate3.no_sys_sql", "处置禁止使用系统 SQL 或内部函数")
        if any(_SYS_SQL_RE.search(s) for s in act.kb_conditions):
            yield GateViolation(f"actions[{i}].kb_conditions", "gate3.no_sys_sql", "适用条件包含系统 SQL 或内部函数")
        if j.status not in (*ROOTED_STATUSES, "issues_found") and re.search(
            r"断开|回收连接|结束会话|杀进程|创建索引|重启|\b(?:alter|drop|vacuum|set)\b", act.text, re.I):
            yield GateViolation(f"actions[{i}].root_cause_id", "gate3.action_unlinked_root",
                                "变更建议没有对应的已确证根因")


def _remove_asides(j, ledger, audit, changes):
    fields = {v.field for v in audit.violations if v.rule == "gate1.no_candidate_list"}
    if not fields or j.status not in ROOTED_STATUSES:
        return j, set()
    roots = {root.id: root for root in j.confirmed_root_causes()}
    actions, repaired = list(j.actions), set()
    for i, act in enumerate(actions):
        field = f"actions[{i}].text"
        if field in fields:
            actions[i], notes = detachable_asides(act, grounding.resolve_action_root(act, tuple(roots.values()), ledger), ledger)
            if notes:
                repaired.add(field)
                changes.extend(_note(field, note, "", "未证实的附带推测已剔除，处置只依据所引实测",
                                     act.evidence_ids) for note in notes)
    return replace(j, actions=tuple(actions)), repaired


def _remove_future_handoffs(j, audit, changes):
    actions = list(j.actions)
    for i, act in enumerate(actions):
        parts = action_policy.separate_future_handoff(act)
        field = f"actions[{i}]"
        if parts and not any(v.field.startswith(field) and v.rule.startswith("gate4.") for v in audit.violations):
            actions[i] = replace(act, text=parts[0])
            changes.append(_note(field + ".text", parts[1], "", "另一执行人尚待单独审批的操作不采用", act.evidence_ids))
    return replace(j, actions=tuple(actions))


def _discardable(v, act, ledger):
    if v.rule == "gate3.high_evidence":
        return all(e in ledger.by_id() for e in act.evidence_ids)
    if v.rule == "gate3.action_scope":
        # 调参数与结束会话一样不静默丢弃(v1.7.0):退回并说明原因,由提交者改写或去掉
        return not ({"结束会话", "调参数"} & (action_policy.advice_operations(act) | {act.kind}))
    if v.rule in ("gate3.action_kind", "gate3.action_target", "gate3.action_executor"):
        return not ({"结束会话", "调参数"} & (action_policy.advice_operations(act) | {act.kind}))
    return v.rule in ("gate1.no_candidate_list", "gate1.placeholder", "gate3.empty_text",
                      "gate3.alternatives", "gate3.action_unlinked_root", "gate3.no_env_fact_in_high")


def _audit_actions(j, ledger, audit, changes, errors, repaired=()):
    drop = {}
    for v in audit.violations:
        if v.rule == "gate1.no_candidate_list" and v.field in repaired:
            continue
        pos = re.match(r"actions\[(\d+)\]", v.field)
        if j.status in ROOTED_STATUSES:
            if v.rule == "gate4.rule_not_followed":
                continue  # 从本根候选补齐后再核对规定的做法。
            if pos and _discardable(v, j.actions[int(pos[1])], ledger):
                drop.setdefault(int(pos[1]), []).append(v)
                continue
        if _hard(v, j):
            errors.append(v)
    for i, found in drop.items():
        act = j.actions[i]
        if _unbound_only(act, found):     # 只是没挂根因、没引编号:不把原文列成「不要照写」,模型仍可在方向里自己写
            changes.append(_note(f"actions[{i}]", "", "", UNBOUND_ACTION))
            continue
        reasons = "；".join(dict.fromkeys(v.message for v in found))
        changes.append(_note(f"actions[{i}]", act.to_dict(), "", reasons, act.evidence_ids))
    return replace(j, actions=tuple(a for i, a in enumerate(j.actions) if i not in drop))


# 只因没挂根因、一个实测编号都没引而不采用的自拟处置(v1.7.7):修正只记这一句,原文留空,
# 不进素材「未作为写作依据，不要照写」一节 —— 那一节会让模型连方向模式里该写的处置也不写。其余缘由照旧列出原文。
UNBOUND_ACTION = "一条处置未挂根因，未采用"
_UNBOUND_RULES = ("gate3.action_unlinked_root", "gate3.high_evidence")


def _unbound_only(act, found) -> bool:
    return not act.evidence_ids and not act.candidate_id and all(v.rule in _UNBOUND_RULES for v in found)


def _fill_uncovered(j, ledger, pool, context):
    if j.status not in ROOTED_STATUSES:
        return j
    roots = j.confirmed_root_causes()
    for root in roots:
        covered = {a.role or ("止血" if a.priority == "P0" else "已选择")
                   for a in j.actions if grounding.resolve_action_root(a, roots, ledger) == root}
        options = [row for row in pool.values() if _root_for_candidate(row, roots, root.id)]
        paired = {"止血", "根治"} <= {row["action"]["role"] for row in options}
        for row in options:
            if covered and not paired:
                break
            role = row["action"]["role"]
            # 保留已经选择的做法。同根因可补一个根治方案，或给单选根治的判断补上止血。
            if role in covered or (covered and role != "根治" and not (role == "止血" and covered == {"根治"})):
                continue
            proposed = replace(j, actions=(*j.actions, _from_candidate(row, root)))
            audit = validate(ledger, proposed, **context)
            prefix = f"actions[{len(j.actions)}]"
            if any(v.field.startswith(prefix) or v.rule in ("gate4.rule_conflict", "gate4.anti_pattern", "gate4.rule_not_followed")
                   for v in (*audit.violations, *_safety(proposed))):
                continue
            j = proposed
            covered.add(role)
    return j


def prepare_submission(ledger, raw, *, env_profile=None, catalog=None, initial_corrections=(), waived_precedents=()):
    """waived_precedents:收口时记成「关系尚未核清」的先例(只由 precedent_waiver 传,提交的 JSON 里写了也不认)。"""
    from ..triage.candidates import action_candidates

    changes = list(initial_corrections)
    errors = []
    if isinstance(raw, StructuredJudgment):
        raw = raw.to_dict()
    if not isinstance(raw, Mapping):
        changes.append(_note("judgment", raw, {}, "无法识别的判断已收敛为缺证说明"))
        raw = {}
    data = _expand(_shape(raw, changes), ledger, changes, errors)
    j = StructuredJudgment.from_dict(data)
    if waived_precedents:
        j = replace(j, kb_adoption=replace(j.kb_adoption, unresolved_precedent_ids=tuple(waived_precedents)))
    pool = {row["candidate_id"]: row for row in action_candidates(ledger)} if (
        j.status in ROOTED_STATUSES or any(a.candidate_id for a in j.actions)) else {}
    records = [x for x in data.get("actions") or () if isinstance(x, Mapping)]
    context = dict(env_profile=env_profile, catalog=catalog)
    j = _resolve_actions(j, ledger, records, pool, changes, errors, context)
    j = _link_case_evidence(j, ledger, catalog, changes)
    original = validate(ledger, j, **context)
    current = _remove_future_handoffs(j, original, changes)
    if current != j:
        j = current
        original = validate(ledger, j, **context)
    errors.extend(_safety(j))
    # 回退参数变更的写法要素(人工在平台 / 按变更流程执行、影响面)只核对提交原文,写作投影会摘掉附带表述
    errors.extend(GateViolation(*v) for v in param_rollback.submission_errors(j, ledger))
    cleaned, repaired = _remove_asides(j, ledger, original, changes)
    j = _audit_actions(cleaned, ledger, original, changes, errors, repaired)
    if errors:
        return Submission(j, GateResult(False, tuple(errors), ledger.retry_count, ledger.retry_count >= MAX_RETRIES), tuple(changes), ledger, catalog)
    selected, edits = normalize_material(j, ledger, catalog, env_version=_extract_env_version(env_profile), today=_today_str())
    changes.extend(edits)
    selected = gap_audit.apply(selected, ledger, changes)     # 台账已有实测的来源 / 对象不再写成缺口(v1.7.7 P4a)
    errors.extend(_dropped_parameter_actions(j, edits))
    errors.extend(_emptied_health_actions(j, selected, ledger))
    # 核查投影后的实际动作。被摘除的写作说明不改变已校验的根因或先例判断。
    audit_judgment = replace(j, actions=selected.actions, health_issues=selected.health_issues)
    final = validate(ledger, audit_judgment, **context)
    accepted = _audit_actions(audit_judgment, ledger, final, changes, errors)
    filled = _fill_uncovered(accepted, ledger, pool, context)
    selected = replace(selected, actions=filled.actions)
    if filled.status in ROOTED_STATUSES and filled.actions:
        audit = final if filled == audit_judgment else validate(ledger, filled, **context)
        errors.extend(v for v in audit.violations if v.rule == "gate4.rule_not_followed")
    errors.extend(_missing_actions(selected, edits))
    violations = tuple(errors)
    return Submission(selected, GateResult(not violations, violations, ledger.retry_count,
                      bool(violations) and ledger.retry_count >= MAX_RETRIES), tuple(changes), ledger, catalog)


MAX_TITLE_FIXES = 5          # 兜底标题里最多去掉几处核对不了的数字
_TITLE_SPACES = re.compile(r"\s{2,}")
_TITLE_PUNCT = re.compile(r"\s+(?=[，。；、,;])|(?<=[，。；、,;])\s+")


# 数字边界:紧挨着数字、小数点、千分位逗号的,或隔着冒号、横线、斜线紧挨着数字的(「10:30」的分钟、「12-17」的日),
# 是更大的数(时刻、日期)的一截
_NUM_BEFORE = r"(?<![\d.,])(?<!\d[:：/-])"
_NUM_AFTER = r"(?![\d.,])(?![:：/-]\d)"
# 去掉数字时连带去掉的半截词(v1.7.3 rc9):紧挨在前面的比较词、等号,紧跟在后面的单位与量词。只去数字会留下
# 「单次执行超 被……的 statement_timeout= 取消」「起 个会话」这类断句;连同它们一起去,剩下的仍是完整的说法
_LEAD_LINK = re.compile(r"(?:超过|超出|超|达到|达|高于|低于|大于|小于|多于|少于|不足|将近|接近|约|近|升至|降至|涨到|涨至|增至"
                        r"|>=|<=|[=＝≥≤><~～])\s*$")
_TAIL_UNIT = re.compile(r"^\s*(?:(?:ms|sec|min|[KMGT]i?B|s|h)(?![A-Za-z])|毫秒|秒钟|秒|分钟|小时|天|倍|核|[%％个次条行项笔张])?"
                        r"(?:\s*(?:以上|以下|左右|上下|多|余))?")


def drop_number(title: str, bad: str) -> str:
    """去掉标题里核对不了的那个数字(按数字边界找:「130 个……其中 30 个」里去的是「30」那处,不是「130」里的一截,
    「10:30 起 30 个会话」里去的也不是时刻里的分钟);找不到独立出现的那一处时原样返回。"""
    tail = _NUM_AFTER if bad[-1:].isdigit() else ""
    m = re.search(_NUM_BEFORE + re.escape(bad) + tail, title)
    if not m:
        return title
    head, rest = title[:m.start()], title[m.end():]
    head = head[:len(head) - len(lead.group(0))] if (lead := _LEAD_LINK.search(head)) else head
    rest = rest[unit.end():] if bad[-1:].isdigit() and (unit := _TAIL_UNIT.match(rest)) and unit.group(0).strip() else rest
    return _TITLE_PUNCT.sub("", _TITLE_SPACES.sub(" ", head + rest)).strip()


def _cited(rc):
    """根因所引的全部实测编号(直接引用在前、确证条件在后,去重、保持顺序)。"""
    return tuple(dict.fromkeys((*rc.evidence_ids, *rc.confirm_check.all_ids())))


def _fallback_title(rc, ledger):
    """兜底标题用提交里的 title(1.7.2 rc7):标题被写作投影清空时,素材会拿台账摘要原文当标题。标题仍要过数字与
    对象核对:先去掉其中核对不了的数字(至多 MAX_TITLE_FIXES 处),还过不了就用所指对象名。"""
    from .corrections import Material
    check = Material(ledger, None, "", "")
    rows = grounding.entries(_cited(rc), ledger)
    environment = " ".join(check.environment)
    title = rc.title
    for _ in range(MAX_TITLE_FIXES):
        bad = grounding.ungrounded_number(title, rows, environment)
        fixed = drop_number(title, bad) if bad else title
        if fixed == title:
            break
        title = fixed
    return title if title and check.hypothesis(title, rows) else (rc.primary_object or rc.title)


def _fallback_root(rc, ledger):
    """确证根因 → 潜在根因:所引的全部编号都作直接引用(对象核对看得到确证条件里的记录),标题用提交里的。"""
    return replace(rc, evidence_ids=_cited(rc), title=_fallback_title(rc, ledger) if rc.title else rc.title)


def _object_in(rc, ledger):
    """所引实测的对象里被 primary_object 包含的那个标识(「列=值」串拆开后再配,拆法见 lock_scope.object_names,
    r7-wlmatch 约定的接口)。只是写法不符时才归一:被包含的标识恰好一个;没有或有几个不同的(指向哪个说不准)返回空串。"""
    from .lock_scope import object_names
    names = {name for row in grounding.entries(_cited(rc), ledger) for name in object_names(row.objects)
             if name and "=" not in name and name != rc.primary_object and grounding.mentions(rc.primary_object, name)}
    return names.pop() if len(names) == 1 else ""


def _unsettled_objects(candidate, retried):
    """对象没落定的根因序号:证据门报了对象核对,或写作投影把提交里写了的对象清空了(所引记录未证实完整的对象名称)。"""
    roots = candidate.root_causes
    projected = retried.judgment.root_causes if isinstance(retried.judgment, StructuredJudgment) else ()
    flagged = {i for i in range(len(roots))
               if any(v.field == "root_causes[%d].primary_object" % i for v in retried.result.violations)}
    cleared = {i for i in range(len(roots)) if len(projected) == len(roots)
               and roots[i].primary_object and not projected[i].primary_object}
    return flagged | cleared


def _object_retry(ledger, candidate, retried, context, corrections):
    """潜在根因的对象没落定时(见 _unsettled_objects),把这些根因的 primary_object 归一成所引实测里的标识,
    再过一次证据门;归一不了返回 None。用交给证据门之前的根因(写作投影可能已把核对不了的对象清空)。"""
    failed = _unsettled_objects(candidate, retried)
    if not failed:
        return None
    roots = list(candidate.root_causes)
    notes = list(corrections)
    for i in sorted(failed):
        name = _object_in(roots[i], ledger)
        if not name:
            return None
        notes.append(_note("root_causes[%d].primary_object" % i, roots[i].primary_object, name,
                           "按所引实测里的对象标识归一", _cited(roots[i])))
        roots[i] = replace(roots[i], primary_object=name)
    return prepare_submission(ledger, replace(candidate, root_causes=tuple(roots)), initial_corrections=tuple(notes),
                              **context)


def potential_fallback(ledger, submission, *, env_profile=None, catalog=None):
    """已确证根因过不了证据门时，改按潜在根因收口(v1.6.1)。

    白名单脚本取不到能把对象、时段与影响连起来的证据时，确证四条件凑不齐，但每个根因本身仍有本次实测支撑。
    此时保留按影响排序的前 3 个作潜在根因，连同挂在它们身上的处置重新过一遍证据门(对象、实测引用与处置规则照旧)；
    仍不过的返回 None，由调用方按「还不能确定根因」收口。

    1.7.2 rc7:所引的全部编号(直接引用与确证条件)都保留为直接引用;标题用提交里的 title(见 _fallback_title),
    不让素材拿台账摘要原文当标题;对象核对没过或被写作投影清空时,用所引实测里被 primary_object 包含的那个标识归一后再试一次
    (白名单取数的对象是「列=值」串,判断里常写成「<库名> 库」「<应用名> 的事务会话」)。
    """
    j = submission.judgment if isinstance(submission, Submission) else submission
    previous = submission.corrections if isinstance(submission, Submission) else ()
    context = dict(env_profile=env_profile, catalog=catalog)
    filled = proof_fill.fill(j, ledger)       # 先按台账里现成的确证组合补齐空缺的确证条件再试一次(v1.7.7 P3)
    if filled is not None:
        note = _note("root_causes.confirm_check", "", filled[1], proof_fill.REASON, filled[1])
        again = prepare_submission(ledger, filled[0], initial_corrections=(*previous, note), **context)
        if again.result.ok:
            return again
    candidate = _as_potential(j, ledger)
    if candidate is None:
        return None
    note = _note("status", "confirmed", "potential", "确证四条件未齐，按潜在根因收口")
    retried = prepare_submission(ledger, candidate, initial_corrections=(*previous, note), **context)
    again = _object_retry(ledger, candidate, retried, context, (*previous, note))
    if again is not None and again.result.ok:
        return again
    return retried if retried.result.ok else None


def _as_potential(j, ledger):
    """已确证的判断改成潜在根因(按影响排序的前 3 个,处置只留挂在它们身上的);不是已确证的返回 None。"""
    if not isinstance(j, StructuredJudgment) or j.status != "confirmed":
        return None
    roots = tuple(_fallback_root(rc, ledger) for rc in j.confirmed_root_causes()[:MAX_POTENTIAL_CAUSES])
    if not roots:
        return None
    kept = {r.id for r in roots}
    actions = tuple(a for a in j.actions if not a.root_cause_id or a.root_cause_id in kept)
    return replace(j, status="potential", root_causes=roots, root_cause=None, secondary_cause=None, actions=actions)


PRECEDENT_WAIVER_NOTE = "修正机会用完仍未说清与这些先例的区别，按「与先例的关系尚未核清」写明后收口"


def waive_pending_precedents(ledger, candidate, first, *, notes=(), env_profile=None, catalog=None):
    """first(candidate 过证据门的结果)的退回项全是先例没采用(gate4.precedent_not_adopted)时,把这几条先例记成
    「关系尚未核清」再过一次证据门,其余规则(实测引用、处置、禁忌)照旧核对;过了返回新的 Submission,否则 None。
    不看判断的 status:precedent_waiver 只对有根因的判断调它(render 收口),巡检兜底对任何已过门的结论包都调它
    (结论包里是投影后的判断,先例说明被摘掉)。"""
    pids = kb_policy.pending_precedents(first.result.violations)
    if not pids or any(v.rule != kb_policy.NOT_ADOPTED_RULE for v in first.result.violations):
        return None
    waived = prepare_submission(ledger, candidate, waived_precedents=pids, env_profile=env_profile, catalog=catalog,
                                initial_corrections=(*notes, _note("kb_adoption.unresolved_precedent_ids", "",
                                                                   "、".join(pids), PRECEDENT_WAIVER_NOTE)))
    return waived if waived.result.ok else None


REPEATED_PRECEDENT_NOTE = "上次已因先例退回过一次，这几条先例记成「与先例的关系尚未核清」"


def waive_repeated_precedents(ledger, submission, raw, *, env_profile=None, catalog=None, initial_corrections=()):
    """先例没说清只退回一次(v1.7.8):台账已记过退回(retry_count ≥ 1)、这次仍有先例没采用时,
    把这几条先例记成「关系尚未核清」重新核对,其余退回项(实测引用、处置、禁忌)照旧。

    先例说明是最常见的退回项:模型连着两次只因先例退回,第三次常常赶在截止之后,被按「还不能确定根因」收口。
    没有先例退回项、第一次提交、或已经过了的,原样返回。"""
    if submission.result.ok or getattr(ledger, "retry_count", 0) < 1:
        return submission
    pids = kb_policy.pending_precedents(submission.result.violations)
    if not pids:
        return submission
    note = _note("kb_adoption.unresolved_precedent_ids", "", "、".join(pids), REPEATED_PRECEDENT_NOTE)
    return prepare_submission(ledger, raw, env_profile=env_profile, catalog=catalog, waived_precedents=pids,
                              initial_corrections=(*initial_corrections, note))

def precedent_waiver(ledger, submission, *, env_profile=None, catalog=None):
    """修正机会用完、只剩「请采用先例或说明区别」没过时(v1.7.3 rc5):不再把整份分析换成「还不能确定根因」。

    先原样、再(已确证的)按潜在根因各试一次:确证条件已齐的不因先例没说清降级,处置优先级照旧;
    退回项全是先例没采用(gate4.precedent_not_adopted)时,把这几条先例
    记成「关系尚未核清」(KbAdoption.unresolved_precedent_ids)再过一次证据门,其余规则(实测引用、处置、禁忌)照旧核对。
    写作素材里写明与这几条先例的异同尚未核实。都不过返回 None(调用方按「还不能确定根因」收口)。"""
    j = submission.judgment if isinstance(submission, Submission) else submission
    if not isinstance(j, StructuredJudgment) or j.status not in ROOTED_STATUSES:
        return None
    previous = submission.corrections if isinstance(submission, Submission) else ()
    context = dict(env_profile=env_profile, catalog=catalog)
    potential = _as_potential(j, ledger)
    tries = [(j, tuple(previous))]
    if potential is not None:
        tries.append((potential, (*previous, _note("status", "confirmed", "potential", "与先例的关系尚未核清，按潜在根因收口"))))
    for candidate, notes in tries:
        first = prepare_submission(ledger, candidate, initial_corrections=notes, **context)
        if first.result.ok:
            return first
        waived = waive_pending_precedents(ledger, candidate, first, notes=notes, **context)
        if waived is not None:
            return waived
    return None


DEFECT_CLOSE_NOTE = "已知缺陷归因的证据未齐，已去掉缺陷归因后收口：%s。"


@dataclass(frozen=True)
class DefectCloseOut:
    """修正机会用完 / 时间不够时的收口回调(v1.7.3,诊断脚本 _close_out 调它、读 close_note)。

    退回项里有已知缺陷归因(gate4.defect_*)的:去掉缺陷归因(defect_claim.strip)再过一次证据门,过了按一般原因收口;
    仍不过的,已确证根因再按潜在根因收口(potential_fallback),都不过返回 None(调用方按「还不能确定根因」收口)。
    没有缺陷退回项时与 potential_fallback 相同。"""
    ledger: EvidenceLedger
    submission: Submission
    env_profile: object = None
    catalog: Optional[Catalog] = None

    @property
    def stripping(self) -> bool:
        return defect_claim.has_defect_violation(self.submission.result.violations)

    @property
    def close_note(self) -> str:
        if getattr(self, "_salvaged", False):
            return close_salvage.SALVAGE_NOTE
        return DEFECT_CLOSE_NOTE if self.stripping else ""

    def __call__(self):
        """先去掉没证据的缺陷归因(有的话),再按潜在根因收口;仍不过、只差先例没说清时按「关系尚未核清」收口(v1.7.3 rc5);
        都不过时去掉没过核对的部分再核对(v1.7.8 close_salvage),仍不过返回 None。"""
        context = dict(env_profile=self.env_profile, catalog=self.catalog)
        j = self.submission.judgment
        base = self.submission
        if self.stripping and isinstance(j, StructuredJudgment):
            note = _note("kb_adoption.defect_verdict", j.kb_adoption.defect_verdict, "", "已知缺陷归因的证据未齐，去掉缺陷归因")
            base = prepare_submission(self.ledger, defect_claim.strip(j),
                                      initial_corrections=(*self.submission.corrections, note), **context)
            if base.result.ok:
                return base
        accepted = (potential_fallback(self.ledger, base, **context)
                    or precedent_waiver(self.ledger, base, **context))
        if accepted is not None:
            return accepted
        rescued = salvage_submission(self.ledger, base, **context)
        if rescued is not None:
            object.__setattr__(self, "_salvaged", True)
        return rescued


def salvage_submission(ledger, submission, *, env_profile=None, catalog=None):
    """收口最后一道(v1.7.8):去掉没过核对的部分再核对,见 close_salvage。submission 可以是 Submission 或判断本身。"""
    j = submission.judgment if isinstance(submission, Submission) else submission
    previous = submission.corrections if isinstance(submission, Submission) else ()
    return close_salvage.salvage(ledger, j, previous, prepare=prepare_submission, as_potential=_as_potential,
                                 env_profile=env_profile, catalog=catalog)


DROPPED_PARAMETER = ("调参建议的正文里没有可采用的做法：参数名要出现在所挂根因的实测里，写出的取值要能在所引实测"
                     "（如变更记录里的旧值）或适用知识原文里找到；做不到就去掉这条调参建议")


DROPPED_PLATFORM = ("平台操作类处置没能采用：正文里有对不上所引实测的分句或数字；平台操作写成「（核实……后，）在管控平台把"
                    "<根因对象>的<哪一项>改回 / 改为<什么>，或开启<什么>（需人工在管控平台操作）」，别的附带说法去掉")


def _dropped_parameter_actions(judgment, edits):
    """自拟的调参数、平台操作类处置被写作投影整条舍弃时明确退回(v1.7.0):不静默丢弃,不剩「没有能落地的处置」。"""
    tuned = {"actions[%d].text" % i: DROPPED_PARAMETER for i, a in enumerate(judgment.actions)
             if a.kind == "调参数" and not a.candidate_id}
    tuned.update({"actions[%d].text" % i: DROPPED_PLATFORM for i, a in enumerate(judgment.actions)
                  if not a.candidate_id and platform_action.applies(a)})
    for change in edits:
        if change.field in tuned and change.reason == "处置正文缺少可采用的做法":
            yield GateViolation(change.field, "gate3.empty_text", tuned[change.field])


def _emptied_health_actions(original, selected, ledger):
    """巡检异常写了处置、写作投影却整条采用不了时明确退回(v1.7.0):不把处置悄悄删成空串。"""
    if original.status != "issues_found" or len(original.health_issues) != len(selected.health_issues):
        return
    for i, (before, after) in enumerate(zip(original.health_issues, selected.health_issues)):
        if before.action.strip() and not after.action.strip():
            rows = grounding.entries(before.evidence_ids, ledger)
            yield GateViolation(f"health_issues[{i}].action", "gate3.health_action_unadopted",
                                health_disposal.explain(before.action, rows))


def _missing_actions(judgment, edits):
    if judgment.status != "issues_found":
        return
    for change in edits:
        if change.field.endswith(".text") and change.reason == "处置正文缺少可采用的做法":
            yield GateViolation(change.field, "gate3.empty_text", "建议中缺少证据支持的具体做法")
    cited = {eid for act in judgment.actions for eid in act.evidence_ids}
    for i, issue in enumerate(judgment.health_issues):
        if not issue.action and not cited.intersection(issue.evidence_ids):
            yield GateViolation(f"health_issues[{i}].action", "gate3.empty_text", "已确证的巡检异常缺少对应的有效建议")
