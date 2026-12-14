"""按命中条目逐项检查采用、动作禁忌及其区分证据。"""
from __future__ import annotations

import re
from typing import Mapping

from ..kb import supersede, versions
from . import action_policy
from ..kb.text import normalize, query_tokens
from .grounding import _in_window, app_target_matches_session, entries, item_text, resolve_action_issue, resolve_action_root

HIGH_SCORE_PRECEDENT = 0.45
_NEG = r"(?:不应该?|不要|不宜|不可|不能|不得|不必|不建议|禁止|严禁|切勿|避免|无需|无须|拒绝|没有?|未曾|并未|勿|未|不)"
_SPLIT = re.compile(r"[。，；,;！!？?\n]|但(?:是)?|然而|而是|随后|然后|改为")
_VERBS = {
    "终止": r"终止|终结|结束|中止|断开|切断|强杀|杀掉|杀死|干掉|踢掉|踢出|掐断|断掉|关闭|关掉|停掉|kill|terminate",
    "回收": r"回收|归还",
    "回滚": r"回滚|rollback",
    "调大": r"调大|调高|增大|增高|提高|增加|上调|扩大|升高|加大|扩容",
    "调小": r"调小|调低|减小|降低|减少|下调|缩小|缩减",
    "调整": r"调整|修改|更改|改动|设置",
    "重启": r"重启|重新启动|restart",
    "删除": r"删除|移除|删掉|drop",
    "全量清理": r"vacuum\s+full",
}
_NOISE = re.compile(r"严禁|禁止|不要|不建议|切勿|避免|不得|不可|不应|直接|盲目|立即|随意|强制|执行|建议")
_SESSION = re.compile(
    r"后端(?:进程|线程|会话)?|后台(?:进程|线程)|(?<!审批)(?<!流程)进程|(?<!应用)线程|"
    r"会话|连接(?!池)|session_?id|session|backend_pid|backend|thread_id|lwtid|\bpid\b|\bthread\b",
    re.I | re.ASCII,
)
# 「清理」可以以日志为对象。只有实际处置的是会话/后端，才与终止会话具有同样的后果。
_SESSION_END = re.compile(
    _VERBS["终止"] + r"|清理掉?|清掉|清除|回收掉?|释放|(?<!误)杀(?=\s*(?:会话|进程|线程|连接|后端|根|阻塞|持锁|\d))",
    re.I,
)
_HARD_KILL_VERB = re.compile(r"强杀|杀掉|杀死|干掉|踢掉|踢出|掐断|kill|terminate|(?<!误)杀", re.I)
_DB_ACTOR = re.compile(r"数据库(?:侧|里|中|端)|服务端|(?:由|请|让)\s*(?:值班\s*)?(?:dba|运维|管理员)", re.I)
_APP_ACTOR = re.compile(r"应用(?:侧|端|方|组|负责人)?|连接池", re.I)
_APP_FAIL_SHIFT = re.compile(r"无法|不能|无响应|未响应|失败|超时|处理不了|失效|通知|告知|打招呼")
_DBA_DISPOSE = re.compile(
    r"DBA\s*(?:直接|强行|人工|手工)?(?:处置|处理|清理)(?:该|根|阻塞|持锁|异常|目标|\d+|\s)*(?:会话|进程|连接|后端)"
    r"|\bpg_(?:terminate|cancel)_backend\s*\("
    r"|\balter\s+system\s+kill\s+session\b",
    re.I,
)
_SESSION_QUALIFIER = re.compile(
    r"(?:掉|掉了|数据库(?:侧|端|里|中)?|库里|服务端|后台|后端|进程|异常|目标|相应|对应|指定|该|这个|这条|上述|当前|"
    r"残留|失效|业务|根|阻塞|阻塞源|空闲|持锁|故障|无响应|已经?核对(?:身份)?|已确认|直接|强行|强制|立即|人工|手工|"
    r"号|编号|pid|sessionid|为|[=:：#/]|\d+|的|[（(][^）)]{1,24}[）)]|"
    r"the|stuck|blocking|idle|root|\s)*",
    re.I,
)
_SESSION_SUFFIX = re.compile(
    r"(?:\s*(?:号|编号|为|[=:：#/]|pid|sessionid|\d+|[（(][^）)]{1,24}[）)]|"
    r"上|给|直接|强制|强行|安全|立即|立刻|马上|人工|手工|执行|进行|做|"
    r"由\s*(?:值班\s*)?(?:dba|运维|管理员)|请\s*(?:值班\s*)?(?:dba|运维|管理员)))*\s*",
    re.I,
)
_SESSION_ARTIFACT = re.compile(r"\s*(?:号?\s*[=:：#]?\s*\d+)?\s*(?:的\s*)?"
                               r"(?:过期|异常|运行|历史|采样|跟踪|诊断|临时|执行)*"
                               r"(?:日志|记录|文件|快照|缓存|指标|统计|列表|报告)")
_NO_APPROVAL = re.compile(
    r"(?:无需|无须|不必|不用|不需要|不经(?:过)?|未经(?:过)?|没有(?:经过)?|没经过|没走|不走|未走|省去|省略|略过|缺乏|缺少|"
    r"跳过|绕过|免除|免去?|不等|不待|未获(?:得)?|未取得|没拿到|未拿到|正在|等待|尚待|有待|边等|在等)"
    r"[^，,。；;]{0,8}(?:变更)?(?:审批|工单|流程|业务(?:方)?(?:确认|同意|批准|授权|许可)|获准|获批)"
    r"|(?:无|待)\s*(?:任何|相关|正式)?(?:变更|业务(?:方)?)?(?:审批|确认|工单|授权|许可)"
    r"|(?:审批|申请|工单)[（(\s]*(?:前|中|流程中|待批|待审|未决|挂起|被(?:拒|驳回|否决|退回)|未予?(?:通过|批准|同意)|"
    r"(?:尚|仍|还)?(?:未|没)(?:有)?(?:通过|完成|同意|批准|获批|落[地实]|下来)|不通过|不同意|不批准|驳回|否决)"
    r"|业务(?:方)?(?:不同意|拒绝|未同意|未批准|驳回|否决|不予批准)"
    r"|(?:事后|后续|先.{0,6}后)(?:补|再走|再补)?(?:审批|确认|报备|工单)"
    r"|(?:未|不|没)获(?:准|批)"
)
_COST_ONLY_CONFIRM = re.compile(
    r"业务(?:方)?确认(?:(?![、，,；;。]|同意|批准|许可|授权|可(?:以)?断开|(?:并且?|且)评估).){0,30}?"
    r"(?:代价|影响|后果|风险|成本)"
)
_APP_POOL_VERB = re.compile(r"回收掉?|归还|释放|关闭|清理掉?|清掉", re.I)
_DB_TARGET_QUAL = re.compile(r"数据库|库里|服务端|后台|后端", re.I)
_SESSION_TO_CONN = re.compile(
    r"[\s=:：#/\d]*(?:对应的?|的)?(?:异常|空闲|持锁|阻塞|故障|该|这[个条]?|上述|应用(?:侧|端)?|连接池(?:中|里)?)*连接(?!池)",
    re.I,
)


def _parts(value):
    return (value,) if isinstance(value, str) else tuple(value or ())


def _verbs(text):
    return {name for name, pattern in _VERBS.items() if re.search(pattern, text, re.I)}


def _negated(clause, position):
    prefix = clause[max(0, position - 48):position]
    if re.search(r"(?:不是不|并非不|不能不|不得不|不可不)(?:去|把|将|首选|优先|数据库|侧|端|直接|强行|强制|立即|由|请|dba|\s)*$", prefix, re.I):
        return False
    negations = list(re.finditer(_NEG, prefix))
    if not negations:
        return False
    between = prefix[negations[-1].end():]
    return not re.sub(r"直接|立即|盲目|强行|强制|随意|自行|贸然|手工|人工|首选|优先(?:选择|采用|考虑)?|数据库|运维|异常|阻塞|会话|后端|进程|"
                      r"再|去|让|把|将|由|请|从|在|侧|里|[a-z_0-9=]+|\s", "", between)


def _is_app_only_conn(before, verb_text, obj_text, qualifier="", after_obj=""):
    if _HARD_KILL_VERB.fullmatch(verb_text) or _DB_TARGET_QUAL.search(qualifier):
        return False
    is_conn = bool(re.fullmatch(r"连接", obj_text))
    is_sess_conn = (bool(re.fullmatch(r"会话", obj_text))
                    and bool(_APP_POOL_VERB.fullmatch(verb_text))
                    and bool(_SESSION_TO_CONN.match(after_obj)))
    if not (is_conn or is_sess_conn):
        return False
    actors = list(_APP_ACTOR.finditer(before))
    if not actors:
        return False
    after_app = before[actors[-1].end():]
    return not _DB_ACTOR.search(after_app) and not _APP_FAIL_SHIFT.search(after_app)


def _ends_session(clause):
    for m in _DBA_DISPOSE.finditer(clause):
        if not _negated(clause, m.start()):
            return True
    for verb in _SESSION_END.finditer(clause):
        before, after = clause[:verb.start()], clause[verb.end():]
        if _negated(clause, verb.start()):
            continue
        for obj in _SESSION.finditer(after):
            qual, tail = after[:obj.start()], after[obj.end():]
            if _SESSION_QUALIFIER.fullmatch(qual) and not _SESSION_ARTIFACT.match(tail):
                if not _is_app_only_conn(before, verb.group(), obj.group(), qual, tail):
                    return True
        for obj in _SESSION.finditer(before):
            if _SESSION_SUFFIX.fullmatch(before[obj.end():]):
                qual = before[max(0, obj.start() - 12):obj.start()]
                if not _is_app_only_conn(before[:obj.start()], verb.group(), obj.group(), qual):
                    return True
    return False


def _clause_hits(anti, clause):
    verbs = _verbs(anti)
    if _SESSION.search(anti) and ("终止" in verbs or _ends_session(_NOISE.sub("", anti))):
        return _ends_session(clause)
    if verbs:
        for verb in verbs:
            pattern = "|".join((_VERBS["调整"], _VERBS["调大"], _VERBS["调小"])) if verb == "调整" else _VERBS[verb]
            if not any(not _negated(clause, m.start()) for m in re.finditer(pattern, clause, re.I)):
                continue
            if verb == "回收" and _SESSION.search(anti):
                return bool(_SESSION.search(clause))
            if verb == "回滚" and "事务" in anti:
                return "事务" in clause or "rollback" in clause
            if verb == "全量清理":
                return True
            operands = re.findall(r"[a-z][a-z0-9_]+", re.sub(_VERBS[verb], "", anti))
            if operands:
                return all(re.search(r"(?<![a-z0-9_])" + re.escape(x) + r"(?![a-z0-9_])", clause) for x in operands)
            obj_tokens = set(query_tokens(_NOISE.sub("", re.sub(_VERBS[verb], "", anti))))
            if obj_tokens and obj_tokens & set(query_tokens(clause)):
                return True
        return False
    needle = _NOISE.sub("", anti).strip()
    if not needle:
        return False
    pos = clause.find(needle)
    if pos >= 0:
        return not _negated(clause, pos)
    tokens = set(query_tokens(needle))
    return (len(tokens) >= 2 and len(tokens & set(query_tokens(clause))) / len(tokens) >= 0.7
            and not re.search(_NEG, clause))


def _action_matches(instruction, action):
    return any(_clause_hits(normalize(instruction), normalize(clause)) for clause in _SPLIT.split(action) if clause.strip())


def _prohibition(clause):
    if re.search(r"禁止|严禁|不得|不可|不能|不宜|不应|不建议|不允许|不要|切勿|避免", clause):
        return True
    return any(_negated(clause, m.start()) for pattern in _VERBS.values()
               for m in re.finditer(pattern, clause, re.I))


def _required_operations(body):
    """有明确操作且无待核前提的强制条文，必须落实到实际建议。"""
    for clause in _SPLIT.split(body):
        if re.search(r"如果|若|仅当|除非|前提|满足.{0,16}时", clause):
            continue
        if not re.search(r"必须|务必|须先|需先|应当", clause) or _prohibition(clause):
            continue
        if _required_kind(clause) and not re.search(r"或者|或是|二选一|择一", clause):
            yield clause


# 在区分条件与实测值之间检查方向；只复述先例的适用条件是正证。
_OPPOSITES = (
    (r"idle in transaction|事务内空闲|空闲事务", r"state\s*=\s*active|活跃执行|正在执行|会话活跃"),
    (r"业务高峰|业务峰值|高峰期", r"停机(?:维护)?窗|维护时段|业务低峰|非业务高峰"),
    (r"主库|primary", r"备库|standby"),
    (r"全表扫描|seq scan", r"索引扫描|index scan"),
)
_PROPERTY = re.compile(r"(?<![a-z0-9_])([a-z][a-z0-9_.]*)\s*=\s*([a-z0-9_.-]+)")


def _contradicts(condition, fact, reason):
    for pair in _OPPOSITES:
        for expected, actual in (pair, pair[::-1]):
            if re.search(expected, condition) and re.search(actual, fact) and re.search(actual, reason):
                return True
    observed = dict(_PROPERTY.findall(fact))
    for key, expected in _PROPERTY.findall(condition):
        actual = observed.get(key)
        if actual and actual != expected and (key, actual) in _PROPERTY.findall(reason):
            return True
    return False


def _refuted(record, rows, reason, roots):
    if not rows or not reason:
        return False
    notes = [record.get(k) for k in ("distinguishing_evidence", "title", "rule", "historical_observation")]
    notes.extend(_parts(record.get("anti_patterns")))
    condition = normalize(" ".join(str(n) for n in notes if n))
    objects = {o for it in roots for o in it.objects}
    for row in rows:
        if row.objects and objects and not objects.intersection(row.objects):
            continue
        fact = normalize(f"{item_text(row)} {row.metric}={row.value}")
        if _contradicts(condition, fact, normalize(reason)):
            return True
    return False


def resolve_reference(ref_id, ledger, catalog, group=None):
    """只接受实有编号、登记别名或唯一短案例号。"""
    groups = [ledger.kb_hits.get(group, ())] if group else ledger.kb_hits.values()
    hits = {p["id"]: p for rows in groups for p in rows if isinstance(p, Mapping) and p.get("id")}
    entry = catalog.by_id().get(ref_id) if catalog else None
    wanted = {"rules": "norm", "precedents": "case"}.get(group)
    hit = hits.get(ref_id) or {}
    if (entry and (entry.archived or (wanted and entry.type != wanted))) or hit.get("archived") or hit.get("status") in ("archived", "superseded", "deprecated"):
        return None, None
    if re.fullmatch(r"S[1-4]-\d{8}", ref_id):
        long_ids = {key for key in hits if key.startswith(ref_id + "-")}
        if catalog:
            long_ids.update(e.id for e in catalog.entries if e.type == "case" and e.id.startswith(ref_id + "-"))
        if len(long_ids) > 1:
            return None, None
        if long_ids:
            key = long_ids.pop()
            return (catalog.by_id().get(key) if catalog else None), hits.get(key) or hits.get(ref_id)
    return entry, hits.get(ref_id)


def canonical_id(ref_id, ledger, catalog, group=None):
    entry, hit = resolve_reference(ref_id, ledger, catalog, group)
    return entry.id if entry else (hit or {}).get("id", "")


def _source(hit, cat):
    entry = cat.by_id().get(hit.get("id")) if cat is not None else None
    if entry is None:
        return hit
    meta = entry.meta or {}
    return {**hit, **meta, "type": entry.type, "title": entry.title, "summary": entry.summary, "verification": entry.verification or hit.get("verification"),
            "archived": entry.archived, "distinguishing_evidence": (meta.get("sections") or {}).get("区分证据")
            or hit.get("distinguishing_evidence")}


def _applicable(row, env_version, today):
    if row.get("archived") or row.get("superseded_by") or supersede.fully_superseded(row) or row.get("status") in ("archived", "superseded", "deprecated"):
        return False
    if row.get("expires_at") and str(row["expires_at"])[:10] < today:
        return False
    return not (env_version and row.get("versions") and
                versions.judge(dict(row), {"version": env_version}).state == versions.NOT_APPLICABLE)


def _mandatory(row):
    if str(row.get("severity") or "").lower() in ("warn", "warning", "info"):
        return False
    strengths = " ".join(str(row.get(k) or "") for k in ("severity", "verification")).strip()
    if re.search(r"强制|必须|严禁|\b(?:error|must|mandatory|critical|high)\b", strengths, re.I):
        return True
    if re.match(r"^GS-[A-Z]+-\d+", str(row.get("id") or ""), re.I) and not str(row.get("severity") or "").strip():
        return True
    return bool(re.search(r"必须|严禁|不得|强制|不直接", str(row.get("rule") or row.get("title") or "")))


def _required_kind(clause):
    if re.search(r"合批|合并.{0,6}(?:提交|小事务)|批量提交", clause):
        return "合并小事务"
    if re.search(r"应用|连接池", clause) and re.search(r"回收|回滚|收短|归还|释放|结束.{0,4}事务", clause):
        return "应用侧处理"
    kinds = action_policy.text_operations(clause)
    return next(iter(kinds)) if len(kinds) == 1 else ""


def _app_first(body):
    return bool(re.search(r"(?:先|优先|首选|第一).*?(?:应用|连接池)|(?:应用侧|连接池).*?(?:优先|先行)", body)
                and re.search(r"回收|归还|回滚|释放|事务边界|收短事务|缩短事务", body))


def _prior_app_action(judgment, index, ledger):
    end = judgment.actions[index]
    roots = judgment.confirmed_root_causes()
    def subject(action):
        if judgment.status == "issues_found":
            return resolve_action_issue(action, judgment.health_issues)
        return resolve_action_root(action, roots, ledger)
    root = subject(end)
    if root is None:
        return False
    return any(a.kind == "应用侧处理" and a.executor == "应用侧" and a.approval in ("不需要", action_policy.GRANTED)
               and app_target_matches_session(a, end, root, ledger)
               and subject(a) == root for a in judgment.actions[:index])


def _app_failed(ledger, target):
    # 分支自报不能替代同一目标的应用回收结果。
    branch_items = [e for branch in ledger.branches for e in branch.evidence]
    for row in ledger.items:
        if (row.kind == "measured" and row.confirmed and row.metric == "connection_reclaim_failed"
                and row.value is True and target in {action_policy.session_id(o) for o in row.objects}
                and (not ledger.eval_window or row.ts and _in_window(row.ts, ledger.eval_window))
                and not any(e.source == row.source and e.metric == row.metric and e.objects == row.objects
                            and e.value == row.value for e in branch_items)):
            return True
    return False


def _decision_conflict(clause, row, judgment, index, ledger):
    act = judgment.actions[index]
    if (act.kind == "结束会话" and _SESSION.search(clause) and
            (_ends_session(_NOISE.sub("", clause)) or "终止" in _verbs(clause))):
        conditional = re.search(r"直接|首选|优先|首要|第一选择", clause)
        if not conditional or re.search(r"任何情况|一律|绝不允许", clause):
            return True
        return not _fallback_allowed(row, judgment, index, ledger)
    prohibited = action_policy.text_operations(_NOISE.sub("", clause))
    if act.kind in prohibited and act.kind != "调参数":
        return True
    if act.kind == "调参数" and "调参数" in prohibited:
        param = action_policy.parameter_name(act.target)
        if param and re.search(r"(?<![a-z0-9_])" + re.escape(param) + r"(?![a-z0-9_])", clause, re.I):
            if not (_verbs(clause) & {"调大", "调小"}) or not (_verbs(act.text) & {"调大", "调小"}):
                return True
    return _action_matches(clause, "。".join((act.text, act.verify, act.rollback)))


def _fallback_allowed(row, judgment, index, ledger):
    act = judgment.actions[index]
    if (act.executor != "DBA" or act.approval != action_policy.GRANTED or
            not _prior_app_action(judgment, index, ledger)):
        return False
    terms = "。".join((str(row.get("rule") or row.get("title") or ""),
                       *map(str, _parts(row.get("action_conditions")))))
    if re.search(r"(?:应用|回收|连接池).{0,18}(?:无响应|未响应|失败|未生效|无法|处理不了|超时)", terms):
        return _app_failed(ledger, action_policy.session_id(act.target))
    return True


def action_sources(action, kb_adoption, ledger, catalog, env_version="", today=""):
    """取该项实际采用且现行的处置原文，禁忌、标识和检索分数不能作为正面依据。"""
    ids = dict.fromkeys((getattr(action, "kb_ref_id", ""), *kb_adoption.adopted_rule_ids, *kb_adoption.matched_ids()))
    out = []
    for ref in filter(None, ids):
        entry, hit = resolve_reference(ref, ledger, catalog)
        row = _source({**(hit or {}), "id": entry.id} if entry else hit or {}, catalog)
        kind = (entry.type if entry else row.get("type") or row.get("kind") or
                next((t for g, t in (("rules", "norm"), ("precedents", "case"), ("runbooks", "runbook"))
                      if hit in ledger.kb_hits.get(g, ())), ""))
        if (kind not in ("norm", "rule", "runbook", "case") or row.get("docset")
                or not _applicable(row, env_version, today)):
            continue
        applies = row.get("applies") or {}
        bound = (applies.get("versions") if isinstance(applies, Mapping) else None) or row.get("versions")
        if bound and (not env_version or versions.version_matches(bound, env_version) is not True):
            continue
        if kind == "case" and (row.get("conclusion") or row.get("verification")) != "已确认":
            continue
        sections = row.get("sections") or {}
        parts = [row.get(k) for k in ("rule", "action", "title", "summary")]
        if isinstance(sections, Mapping):
            parts.extend(sections.get(k) for k in ("处置", "操作步骤", "处置步骤", "适用场景"))
        for part in parts:
            for word in re.split(r"[。；;，,\n]", str(part or "")):
                if word.strip() and not _prohibition(word):
                    out.append(word.strip())
    return tuple(dict.fromkeys(out))


def _high_score(case):
    try:
        return case.get("conclusion") == "已确认" and float(case.get("score") or 0) >= HIGH_SCORE_PRECEDENT
    except (TypeError, ValueError):
        return False


def adoption_errors(ledger, judgment, cat, env_version, today):
    kb = judgment.kb_adoption
    if kb.precedent_matched and not kb.precedent_id:
        yield "kb_adoption.precedent_id", "gate4.precedent_id", "匹配先例时必须给出真实的案例编号"
    if not kb.precedent_matched and kb.adopted_precedent_ids:
        yield "kb_adoption.adopted_precedent_ids", "gate4.precedent_id", "补充采用的案例与未匹配先例的声明矛盾"
    if not kb.precedent_matched and not kb.precedent_note:
        yield "kb_adoption.precedent_note", "gate4.precedent_note", "请交代先例的核对结果"
    refs = entries(kb.rejected_precedent_evidence_ids, ledger)
    if len(refs) != len(set(kb.rejected_precedent_evidence_ids)):
        yield "kb_adoption.rejected_precedent_evidence_ids", "gate4.refutation", "反证必须全部来自已确认的实测记录"
        refs = []
    roots = entries([eid for r in judgment.confirmed_root_causes() for eid in r.evidence_ids], ledger)
    for hit in ledger.kb_hits.get("rules", ()):
        if not isinstance(hit, Mapping):
            continue
        row = _source(hit, cat)
        rid = row.get("id")
        if not rid or not _applicable(row, env_version, today) or not _mandatory(row):
            continue
        if _refuted(row, refs, kb.not_adopted_reason, roots):
            continue
        if rid not in kb.adopted_rule_ids:
            yield "kb_adoption.adopted_rule_ids", "gate4.rule_not_adopted", f"请采用规范 {rid} 或以实测说明不适用"
        body = str(row.get("rule") or row.get("title") or "")
        yield from _rule_operations(rid, row, body, judgment, ledger)
    yield from _case_errors(ledger, judgment, cat, env_version, today, refs, roots)


def _rule_operations(rid, row, body, judgment, ledger):
    forbidden = [c for c in _SPLIT.split(body) if _prohibition(c)]
    if judgment.status == "confirmed":
        for required in _required_operations(body):
            kind = _required_kind(required)
            if not any(a.kind == kind and (kind != "应用侧处理" or a.executor == "应用侧")
                       for a in judgment.actions):
                yield "actions", "gate4.rule_not_followed", f"建议缺少规范 {rid} 明确要求的操作：{required}"
    for i, act in enumerate(judgment.actions):
        if act.kind == "结束会话" and _app_first(body) and not _fallback_allowed(row, judgment, i, ledger):
            yield f"actions[{i}].kind", "gate4.rule_conflict", f"处置顺序或应用侧前提不符合规范 {rid}"
        elif any(_decision_conflict(c, row, judgment, i, ledger) for c in forbidden):
            yield f"actions[{i}].kind", "gate4.rule_conflict", f"建议与已命中规范 {rid} 的禁止条款相抵触"


def _case_errors(ledger, judgment, cat, env_version, today, refs, roots):
    from ..triage.knowledge import lock_comparisons

    kb = judgment.kb_adoption
    cases = {p["id"]: p for p in ledger.kb_hits.get("precedents", ()) if isinstance(p, Mapping) and p.get("id")}
    matched = {canonical_id(pid, ledger, cat, "precedents") for pid in kb.matched_ids()}
    matched.discard("")
    for pid in matched:
        cases.setdefault(pid, {"id": pid})
    direct = entries([eid for r in judgment.confirmed_root_causes() for eid in r.confirm_check.chain_closed_ids], ledger)
    contradicted = {row["case_id"] for row in lock_comparisons(direct, cases.values(), ledger, cat)}
    if refs and matched and not (set(cases) - matched):
        yield "kb_adoption.rejected_precedent_evidence_ids", "gate4.refutation", "同一先例不能同时采用和证伪"
    for pid, hit in cases.items():
        case = _source(hit, cat)
        adopted = canonical_id(pid, ledger, cat, "precedents") in matched
        if not _applicable(case, env_version, today):
            if adopted:
                yield "kb_adoption.precedent_id", "gate4.inapplicable", f"先例 {pid} 不适用于当前环境"
            continue
        if adopted and pid in contradicted:
            yield "kb_adoption.precedent_matched", "gate4.refutation", f"先例 {pid} 的根会话状态与本次实测相反，请作为对照"
        if not adopted and not _high_score(case):
            continue
        refuted = not adopted and _refuted(case, refs, kb.not_adopted_reason, roots)
        if not adopted and not refuted:
            yield "kb_adoption.not_adopted_reason", "gate4.precedent_not_adopted", (
                f"请采用先例 {pid}，或在 not_adopted_reason 说明区别并在 rejected_precedent_evidence_ids 引用实测编号")
        for i, act in enumerate(judgment.actions):
            if refuted:
                continue
            conditions = "。".join(map(str, _parts(case.get("action_conditions"))))
            if (act.kind == "结束会话" and _app_first(conditions) and not _fallback_allowed(case, judgment, i, ledger)
                    or any(_decision_conflict(anti, case, judgment, i, ledger)
                           for anti in _parts(case.get("anti_patterns")) if anti)):
                yield f"actions[{i}].text", "gate4.anti_pattern", f"建议触犯先例 {pid} 的禁忌，请核对区分证据"
