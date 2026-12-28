"""把相似案例和有前提的后备处置与本次直接证据关联。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date

from ..kb import versions


def root_state(item):
    if (item.source != "triage.lock_chain" or item.metric not in ("root_waiters", "") or not item.confirmed
            or item.kind != "measured" or not item.objects or not item.objects[0].isdecimal()
            or not isinstance(item.value, (float, int)) or item.value <= 0):
        return ""
    # 仅取首诊拼出的根会话属性，避免把等待端状态或 SQL 字面量当作根的状态。
    header = item.summary.split("挡住", 1)[0].split("持锁方语句", 1)[0]
    state = re.search(r"\bstate=(idle in transaction|active)(?=[，,）)\s]|$)", header)
    return state[1] if state else ""


def current_source(row, ledger):
    from ..evidence import kb_policy

    env = re.split("[，（]", ledger.env_summary.rsplit("｜", 1)[-1], maxsplit=1)[0]
    profile = {"product": env, "version": env.split()[-1] if env.split() else ""}
    return (not row.get("docset") and not row.get("not_applies") and row.get("current") is not False
            and kb_policy._applicable(row, "", date.today().isoformat())
            and versions.judge(row, profile).state == versions.APPLICABLE)


def _case_state(row):
    """先例根会话的状态。区分证据只看说本案的分句(v1.7.3 rc5):对照别案的「那一案……根会话 idle in transaction」
    不是本案的状态,原先整段扫会把热点行、自治事务这类先例误标成空闲事务,与本次 active 的实测「相反」。"""
    from ..evidence import kb_policy

    sections = row.get("sections") if isinstance(row.get("sections"), Mapping) else {}
    own = "。".join(kb_policy._own_clauses(row.get("distinguishing_evidence")))
    for condition in (own, row.get("title"), row.get("historical_observation"), sections.get("现场")):
        if not isinstance(condition, str) or not condition:
            continue
        idle = re.search(r"idle in transaction|事务内空闲|空闲事务", condition, re.I)
        active = re.search(r"state\s*=\s*active|活跃事务|活跃长事务|活跃执行", condition, re.I)
        if idle or active:
            if idle and active or re.search(r"排除|并非|不是|不属于|无证据|未发现", condition):
                return ""
            return "idle in transaction" if idle else "active"
    return ""


def lock_comparisons(items, cases, ledger, catalog=None):
    from ..evidence import kb_policy
    from .candidates import _current_record

    roots = [(i, root_state(i)) for i in items if i.source == "triage.lock_chain" and _current_record(i, ledger)]
    if not roots or any(not state for _, state in roots):
        return []
    comparisons = []
    for hit in cases:
        if not isinstance(hit, Mapping) or not hit.get("id"):
            continue
        row = kb_policy._source(hit, catalog)
        if (not current_source(row, ledger) or row.get("conclusion") != "已确认" or row.get("superseded")
                or not re.search(r"持锁|阻塞|锁等待|等锁|排队", " ".join(str(row.get(k) or "") for k in
                               ("title", "distinguishing_evidence", "historical_observation", "signals")))):
            continue
        expected = _case_state(row)
        if expected and all(state != expected for _, state in roots):
            for item, state in roots:
                comparisons.append(dict(case_id=row["id"], evidence_id=item.id, similarity="持锁事务阻塞后续请求",
                                        expected="state=" + expected, observed="state=" + state))
    return comparisons


def _selected_comparisons(judgment, ledger, catalog, roots, existing):
    """其它先例只有在提交者选择了同对象实测反证后才作对照。"""
    from ..evidence import kb_policy
    from ..evidence.grounding import entries, item_text
    from ..kb.text import normalize
    from .candidates import _current_record

    kb = judgment.kb_adoption
    witnesses = entries(kb.rejected_precedent_evidence_ids, ledger)
    excluded = {c["case_id"] for c in existing} | {
        kb_policy.canonical_id(ref, ledger, catalog, "precedents") for ref in kb.matched_ids()}
    for hit in ledger.kb_hits.get("precedents", ()):
        if not isinstance(hit, Mapping) or not hit.get("id") or hit["id"] in excluded:
            continue
        case = kb_policy._source(hit, catalog)
        if not current_source(case, ledger) or case.get("conclusion") != "已确认" or case.get("superseded"):
            continue
        expected = case.get("distinguishing_evidence") or case.get("title") or ""
        for item in witnesses:
            reason = kb.not_adopted_reason or item.summary
            if not _current_record(item, ledger) or not kb_policy._refuted(case, [item], reason, roots):
                continue
            compared = _shared_symptom(case, item, roots)
            if compared and kb_policy._contradicts(normalize(expected), normalize(item_text(item)), normalize(reason)):
                yield dict(case_id=hit["id"], evidence_id=item.id, similarity=compared, expected=expected,
                           observed=item.summary)
                break


def _shared_symptom(case, sample, roots):
    from ..evidence import kb_policy

    history = " ".join(str(case.get(k) or "") for k in ("title", "distinguishing_evidence", "historical_observation"))
    for symptom, pattern in (("查询执行计划差异", r"扫描|执行计划|索引访问|\bscan\b"),
                             ("事务锁等待", r"持锁|阻塞|锁等待|等锁")):
        if re.search(pattern, history, re.I) and any(re.search(pattern, r.summary, re.I) for r in roots):
            return symptom
    shared = [s for s in kb_policy._parts(case.get("objects")) if s and s in sample.objects]
    return "涉及 " + "、".join(shared) + " 的异常" if shared else ""


_APP_FAILURE = re.compile(
    r"(?P<condition>(?:应用(?:侧|端|方)?|连接池)[^，,。；;]{0,25}?"
    r"(?:无响应|未响应|无法|未能|不能|失败|超时|处理不了)(?:(?![，,。；;]|由|DBA|时|才|方可).){0,24})", re.I)
_DBA_END = re.compile(
    r"(?:由\s*)?DBA\s*(?:经(?:过)?审批|在审批通过后|人工|手工|才可|方可|可|再|\s)*"
    r"(?P<verb>结束|终止|断开)(?:该|对应|此|目标|持锁|根|数据库|的|\s)*(?P<object>会话|连接)?", re.I)
_POOL_STEP = re.compile(r"[，,\s]*(?:并且?|同时|再|且|与)?(?:由)?(?:应用(?:侧|方))?(?:配合|协同)?"
                        r"(?:(?:重置|重建|重启)(?:相应|对应|该)?连接池|连接池(?:重置|重建|重启))[。\s]*")


def _prerequisites(terms, clause, trigger, operation):
    prefix = clause[:trigger.start()].strip()
    if re.fullmatch(r"(?:先(?:经|由).*(?:回收|释放|回滚).*?[，,])?(?:若|仅(?:当|在)?|只有|如果|待)?", prefix):
        prefix = ""
    between = clause[trigger.end():operation.start()].strip(" ，,")
    if re.fullmatch(r"(?:时|后|才|方可|再|走|须|需|经|取得|审批|待|通过|[，,\s])*", between):
        between = ""
    # 保留不同条目中的维护时段、业务确认等前提，不能把复杂限制缩成「应用无响应」。
    extra = [term for term in terms if term != clause and clause not in term]
    return "，".join([*extra, prefix + trigger["condition"] + between])


def _fallback_source(row):
    from ..evidence import action_policy, kb_policy

    # 历史案例里的「当时怎样处理」不是当前操作依据。只读执行条件及现行条文。
    terms = [part.strip() for term in kb_policy._parts(row.get("action_conditions")) if isinstance(term, str)
             for part in re.split(r"[。；;\n]", term) if part.strip()]
    if any(kb_policy._NO_APPROVAL.search(term) or re.search(r"已获批|已取得审批|未获批|当时|免审", term) for term in terms):
        return "", ""
    for value in (*terms, row.get("rule", "")):
        for clause in re.split(r"[。；;\n]", str(value or "")):
            clause = clause.strip()
            trigger = _APP_FAILURE.search(clause)
            operation = _DBA_END.search(clause, trigger.end()) if trigger else None
            if not operation or kb_policy._NO_APPROVAL.search(clause):
                continue
            if any(action_policy.text_operations(term) or re.search(r"\b(?:pg_|gs_|alter\b|drop\b)", term, re.I)
                   for term in terms if term != clause):
                continue
            policy = clause[trigger.end():]
            suffix = clause[operation.end():].strip(" ，,")
            if (kb_policy._prohibition(policy) or re.search(r"拒绝|禁止|撤销|未获批|免审|不得|无需|不能由", clause)
                    or not operation["object"] and operation["verb"] != "断开"
                    or suffix and not _POOL_STEP.fullmatch(suffix)):
                continue
            return clause, _prerequisites(terms, clause, trigger, operation)
    return "", ""


def _absolute_ban(row, body):
    from ..evidence import kb_policy

    clauses = (*kb_policy._SPLIT.split(body), *kb_policy._parts(row.get("anti_patterns")),
               *kb_policy._parts(row.get("action_conditions")))
    for clause in clauses:
        if not isinstance(clause, str) or not kb_policy._prohibition(_APP_FAILURE.sub("", clause)):
            continue
        if not re.search(r"结束|终止|断开|强杀|kill", clause, re.I):
            continue
        if re.search(r"一律|任何情况|无论|绝不", clause) or not re.search(r"首选|优先|第一选择|首要", clause):
            return True
    return False


def fallback_options(item, rows):
    """即使应用回收和授权尚未发生，也可交代规范的条件路径，不创建可执行的结束会话动作。"""
    from . import vacuum_root   # 根会话是自动清理时不给「断开」类后备(v1.6.2,口径同 common/lockholder.py)
    if not root_state(item) or vacuum_root.kind(item) or any(_absolute_ban(row, body) for _, row, body in rows):
        return []
    options = []
    for _, row, _ in rows:
        source, condition = _fallback_source(row)
        if not source:
            continue
        sections = row.get("sections") if isinstance(row.get("sections"), Mapping) else {}
        outcome = str(sections.get("最终验证") or "")
        pool, basis = "", ""
        if re.search(r"(?:重置|重建|重启).{0,8}连接池|连接池.{0,8}(?:重置|重建|重启)", source):
            pool = "应用侧配合重置连接池"
            basis = "知识条文明示"
        elif ("连接池" in source and
              re.search(r"连接池[^。，；]{0,20}(?:取到|借出|返回|分配|发放)(?:了|的是)?(?:失效|无效)连接", outcome)
              and not re.search(r"没有|未(?:再|曾|发现)?|不再|避免|防止", outcome.split("连接池", 1)[-1].split("连接", 1)[0])):
            pool = "应用侧配合重置连接池中的失效连接"
            basis = "依据旧案验证结果提出的配套建议"
        options.append(dict(source_id=row["id"], evidence_id=item.id, target="pid=" + item.objects[0],
                            condition=condition, executor="DBA", operation="人工结束该会话",
                            approval="须取得针对此会话的审批", pool_action=pool, source_text=source,
                            approval_basis="知识条目及本次处置审批要求" if re.search(r"审批|批准|授权", source) else "本次结束会话的审批要求",
                            pool_basis=basis))
    return options


def knowledge_guidance(judgment, ledger, catalog=None):
    from ..evidence import kb_policy
    from .candidates import _current_record, _kb_rows

    if judgment.status != "confirmed":
        return {"comparisons": [], "fallbacks": []}
    by_id = ledger.by_id()
    witnesses = [by_id[eid] for root in judgment.confirmed_root_causes()
                 for eid in root.confirm_check.chain_closed_ids if eid in by_id]
    comparisons = lock_comparisons(witnesses, ledger.kb_hits.get("precedents", ()), ledger, catalog)
    comparisons += list(_selected_comparisons(judgment, ledger, catalog, witnesses, comparisons))
    adopted = {kb_policy.canonical_id(ref, ledger, catalog) for ref in
               (*judgment.kb_adoption.matched_ids(), *judgment.kb_adoption.adopted_rule_ids,
                *(a.kb_ref_id for a in judgment.actions if a.kb_ref_id))}
    fallbacks = []
    for root in judgment.confirmed_root_causes():
        if not any(a.root_cause_id == root.id and a.kind == "应用侧处理" for a in judgment.actions):
            continue
        for eid in root.confirm_check.chain_closed_ids:
            item = by_id.get(eid)
            if item and root_state(item) and _current_record(item, ledger):
                options = fallback_options(item, _kb_rows(ledger, item, catalog))
                fallbacks.extend(option for option in options if option["source_id"] in adopted)
    return {"comparisons": comparisons, "fallbacks": fallbacks}


# 事务内空闲的根会话(v1.6.2):止血只有「负责人核对后提交或回滚」,负责人联系不上时没有下一步;知识库有条目时才有
# 「由 DBA 结束该会话」的后备。这里内置一条同样只作说明的条件后备(不生成「结束会话」处置,执行仍须另批、人工做)。
# 只给事务内空闲的根:正在执行的会话(含同一过程重复拉起)、自动清理、停在提交上的会话,结束它们的代价与做法不同,不给;
# 知识库条文禁止断开会话、本次已采用知识库给的后备、或判断里已有结束该会话的处置时也不给。
MANUAL_CONDITION = "联系不上负责人，或确认这笔事务可以回滚"
MANUAL_OPERATION = "人工结束该会话"
# 结束会话的后果(v1.7.2 rc9 补作业重跑):写作素材里另有 playbook.SESSION_END 写全三件代价,这里只短提一句
# (素材离输出预算很近,这句在素材与回执里各出现一次);写作服务没出正文时的交付段落没有那一条,靠这一句交代
MANUAL_CONSEQUENCE = "未提交的改动会回滚，作业要重跑并核对重复入账"
MANUAL_APPROVAL = "须取得针对此会话的审批"
MANUAL_HINT = "（另有条件后备：DBA 人工结束该会话，提交后自动交代，不单列）"   # 首诊摘要里跟在止血处置后面
# 写作素材里这条后备的条目名(v1.7.2 rc7):原来的「条件后备」被原样抄成正文标签,改成写给写作者的说明
MANUAL_TITLE = "P0 止血没奏效时的下一步（紧跟止血写成「若……，再由……」；条件满足时才做，不是已批准的操作）"


def manual_fallback(item, rows):
    """事务内空闲的根会话、占着大量动态内存的长语句的内置后备(只作说明);不适用时返回 None。rows 同 fallback_options。"""
    from .. import syscommit
    from . import lock_dup, running_mem, vacuum_root

    if item.source == running_mem.SOURCE and item.metric == running_mem.METRIC and item.objects:
        if any(_absolute_ban(row, body) for _, row, body in rows):
            return None
        return dict(evidence_id=item.id, target="pid=" + item.objects[0], condition=running_mem.FALLBACK_CONDITION,
                    executor="DBA", operation=running_mem.FALLBACK_OPERATION,
                    consequence=running_mem.FALLBACK_CONSEQUENCE, approval=MANUAL_APPROVAL, priority="P0")
    if (root_state(item) != "idle in transaction" or vacuum_root.kind(item) or lock_dup.duplicate_statement(item)
            or syscommit.is_commit(lock_dup.holder_statement(item))
            or any(_absolute_ban(row, body) for _, row, body in rows)):
        return None
    return dict(evidence_id=item.id, target="pid=" + item.objects[0], condition=MANUAL_CONDITION, executor="DBA",
                operation=MANUAL_OPERATION, consequence=MANUAL_CONSEQUENCE, approval=MANUAL_APPROVAL, priority="P0")


def manual_text(option):
    return "%s时，由 %s %s（%s）" % (option["condition"], option["executor"], option["operation"], option["consequence"])


def manual_fallbacks(judgment, ledger, catalog=None):
    """已确证、带应用侧处置的根因里,事务内空闲的根会话的内置后备(口径同 knowledge_guidance 的知识库后备)。"""
    from ..evidence.action_policy import session_id
    from .candidates import _current_record, _kb_rows

    if judgment.status != "confirmed":
        return []
    by_id = ledger.by_id()
    covered = {row["evidence_id"] for row in knowledge_guidance(judgment, ledger, catalog)["fallbacks"]}
    ended = {session_id(a.target) for a in judgment.actions if a.kind == "结束会话"}
    options = []
    for root in judgment.confirmed_root_causes():
        if not any(a.root_cause_id == root.id and a.kind == "应用侧处理" for a in judgment.actions):
            continue
        for eid in root.confirm_check.chain_closed_ids:
            item = by_id.get(eid)
            if not item or eid in covered or not _current_record(item, ledger):
                continue
            option = manual_fallback(item, _kb_rows(ledger, item, catalog))
            if option and item.objects[0] not in ended and all(o["evidence_id"] != eid for o in options):
                options.append(dict(option, cause=root.title or root.primary_object))
    return options


def manual_split(act, options, evidence_ids=()):
    """(紧跟这条止血处置交代的内置后备, 其余)。同一根会话的止血后面接着写,免得和别的根因的处置混在一起。"""
    ids = set(evidence_ids or act.evidence_ids)
    here = [o for o in options if act.role == "止血" and act.kind == "应用侧处理" and o["evidence_id"] in ids]
    return here, [o for o in options if o not in here]


def manual_rollback() -> str:
    """结束 / 断开会话的回退(五要素之一):与生产变更补齐的回退同一句(action_defaults.ROLLBACK["结束会话"],v1.7.7),
    不另写一份,两处措辞不会走样。"""
    from ..evidence.action_defaults import ROLLBACK
    return ROLLBACK["结束会话"]


def manual_brief(options):
    """写作素材「建议要素」里的条目(紧跟已通过的处置)。执行方并进「实施方式=由……经审批后人工执行」那句(v1.7.3 rc8,
    与已通过的处置同一写法);后备都要先取得针对这个会话的审批;结束会话撤不回来,回退照 manual_rollback 写(v1.7.7)。"""
    from ..evidence.action_writing import manual_line

    lines = []
    for o in options:
        lines.append("- " + MANUAL_TITLE)
        lines.extend("  " + part for part in (
            "动作要点=" + manual_text(o), "针对根因=" + o["cause"] if o.get("cause") else "",
            "目标对象=" + o["target"], "前置要求=" + o["approval"], "回退=" + manual_rollback(),
            manual_line(o["executor"], True), "所据记录=" + o["evidence_id"]) if part)
    return lines


def manual_paragraphs(options):
    """写作服务没出正文时的交付正文里的段落(回退与素材同一句)。"""
    return ["**止血（P0）的后备**\n\n%s，需人工执行，目标为持锁会话 %s。采取这一步前，%s。关于回退，%s。"
            % (manual_text(o), o["target"], o["approval"], manual_rollback()) for o in options]


# 根会话的直接等待方是排队中的排他 DDL(v1.6.2):DDL 还没拿到锁、后面的读写都排在它后面。先由 DBA 取消(或发起方撤回)这条
# DDL 就能放行后面的请求,再处理根会话。判定在 evidence/lock_scope.queued_ddl_waiter(证据门放行用同一个函数);
# 措辞、执行人与自动清理根会话那条「DBA 取消被挡的 DDL」对齐(vacuum_root.NO_SIDE_EFFECT);自动清理根会话走它自己的处置。
QUEUED_DDL_CODE = "DDL"
QUEUED_DDL_STEP = ("排在持锁会话 %s 后面、还没拿到锁的排他 DDL（%s），由 DBA 取消（或由发起方撤回）这条排队中的 DDL，"
                   "%s；之后改到低峰、带短的锁等待超时重做。")
QUEUED_DDL_BASIS = "锁链上直接等持锁会话的只有这条还没拿到锁的排他 DDL，其余等待会话排在它后面。"
QUEUED_DDL_VERIFY = "这条 DDL 取消或撤回后，排在它后面的业务请求能拿到锁，等锁会话数回落；持锁会话的事务结束前，重做的 DDL 仍会排队。"
QUEUED_DDL_RISK = "取消的 DDL 要改到低峰重做；持锁会话的事务不结束，重做时照样会排队，所以重做前先按根会话的处置处理持锁会话。"


def queued_ddl_action(item):
    """(止血 P0)锁链根是普通业务会话、直接等它的是排队中的排他 DDL 时,先取消这条 DDL;不是这种情形时返回 None。"""
    from ..evidence.lock_scope import queued_ddl_waiter
    from ..evidence.schema import UNKNOWN_ACTION_FIELD, ActionItem
    from . import lock_dup, vacuum_root

    objects = tuple(str(o) for o in (getattr(item, "objects", ()) or ()))
    if not objects or not objects[0].isdecimal() or vacuum_root.kind(item) or lock_dup.duplicate_statement(item):
        return None
    pair = queued_ddl_waiter(item)
    if not pair:
        return None
    waiter = "会话 " + str(pair["waiter_sessionid"]).strip()
    app = str(pair.get("waiter_app") or "").strip()
    named = app + " 发起的" + waiter if app else waiter      # 括号里不用逗号:写作素材按逗号拆要点
    text = QUEUED_DDL_STEP % ("pid=" + objects[0], named, vacuum_root.NO_SIDE_EFFECT)
    # 类别清单里没有「取消语句」,填未知(与自动清理根会话那条一致,不冒充应用侧处理)
    return ActionItem(priority="P0", owner="dba", kind=UNKNOWN_ACTION_FIELD, executor="DBA", approval="需要且待审批",
                      text=text, target=waiter, evidence_ids=(item.id,), manual=True, why=QUEUED_DDL_BASIS,
                      verify=QUEUED_DDL_VERIFY, risk_reason=QUEUED_DDL_RISK, role="止血")
