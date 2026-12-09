"""把模型的选择投影到本次实测和已采用的知识原文，仅保留有依据的原文并记录舍弃项。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from difflib import SequenceMatcher

from .. import guc_policy
from ..kb.text import normalize
from . import action_policy, grounding, kb_policy, lock_scope, relayed_facts
from .schema import DbNormalInfo, FollowupItem
from ..triage.assessment import (
    HISTORY_COVERAGE_SOURCES, LOCK_HISTORY_FOLLOWUP, LOCK_HISTORY_NO_FLUSH_FOLLOWUP, WINDOW_FOLLOWUP,
)
from ..triage.candidates import candidate_causes
from ..triage import normal_metrics


@dataclass(frozen=True)
class Correction:
    field: str
    original: str
    replacement: str
    reason: str
    evidence_ids: tuple = ()

    def to_dict(self):
        return {"field": self.field, "original": self.original, "replacement": self.replacement,
                "reason": self.reason, "evidence_ids": list(self.evidence_ids)}

    @classmethod
    def from_dict(cls, d):
        return cls(*(str(d.get(key) or "") for key in ("field", "original", "replacement", "reason")),
                   tuple(d.get("evidence_ids") or ()))


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Material:
    def __init__(self, ledger, catalog, env_version, today):
        self.ledger = ledger
        self.catalog = catalog
        self.env_version = env_version
        self.today = today
        self.changes = []
        self.environment = (ledger.env_summary, *(str(v) for v in ledger.eval_window.values()))

    def change(self, field, old, new, reason, rows=()):
        if old != new:
            self.changes.append(Correction(field, _as_text(old), _as_text(new), reason,
                                           tuple(dict.fromkeys(it.id for it in rows))))
        return new

    def fact(self, field, value, rows, context=()):
        if not value or _verbatim(value, rows, context):
            return value
        return self.change(field, value, "", "所引来源未证实该表述", rows)

    def hypothesis(self, text, rows):
        """潜在根因的标题就是待确证的假设,原文不必逐字见于实测;但其中的数字与对象仍须出自所引实测。"""
        environment = " ".join(self.environment)
        return bool(text) and not grounding.ungrounded_number(text, rows, environment) and not grounding._named_facts(
            text, rows, environment)

    def root(self, rc, index, context, candidates, *, potential=False):
        path = f"root_causes[{index}]"
        rows = grounding.entries(rc.evidence_ids + rc.confirm_check.all_ids(), self.ledger)
        candidate = candidates.get(rc.candidate_id) or {}
        if potential and self.hypothesis(rc.title, rows):
            title = rc.title
        else:
            title = self.fact(path + ".title", rc.title, rows, (candidate.get("title", ""),))
        points = tuple(s for i, v in enumerate(rc.evidence_points)
                       if (s := self.fact(f"{path}.evidence_points[{i}]", v, rows, self.environment)))
        ids = list(rc.evidence_ids)
        text = " ".join((context, rc.title, rc.impact, rc.db_mechanism, rc.mechanism, *rc.evidence_points))
        _append_timeout_ids(self.ledger, rows, rc, text, path, ids, self.change)
        obj = rc.primary_object
        if obj != candidate.get("primary_object") and not grounding.supports_action_target(obj, rows):
            obj = self.change(path + ".primary_object", obj, "", "所引记录未证实完整的对象名称", rows)
        return replace(rc, title=title, primary_object=obj, evidence_ids=tuple(ids), evidence_points=points,
                       app_view=self.fact(path + ".app_view", rc.app_view, rows),
                       # 判断模板把候选标题原样填作机制:脚本据实测拟的标题,不算未证实的表述
                       db_mechanism=self.fact(path + ".db_mechanism", rc.db_mechanism, rows, (candidate.get("title", ""),)),
                       impact=self.fact(path + ".impact", rc.impact, rows),
                       mechanism=self.fact(path + ".mechanism", rc.mechanism, rows))

    def followup(self, field, value, rows, sources=()):
        if not value or _verbatim(value, rows, sources):
            return value
        step = action_step(value, rows, sources)
        if step and _READ.search(step) and not _METHOD.search(step):
            return self.change(field, value, step, "仅保留与实测相关的原有复查", rows)
        return self.change(field, value, "", "复查或预测缺少所引来源支持", rows)

    def action(self, act, index, roots, judgment):
        # 提交入口已按本次台账还原的候选保留完整字段，不从模型说明二次抽取做法。
        if act.candidate_id:
            return act
        path = f"actions[{index}]"
        root = grounding.resolve_action_root(act, roots, self.ledger)
        ids = act.evidence_ids + (root.evidence_ids + root.confirm_check.all_ids() if root else ())
        rows = grounding.entries(ids, self.ledger)
        if root is not None:
            rows, _ = grounding.waiter_review_rows(act, root, rows, self.ledger)
        sources = kb_policy.action_sources(act, judgment.kb_adoption, self.ledger, self.catalog,
                                           self.env_version, self.today)
        supported = bool(rows or sources)
        if judgment.status == "issues_found":
            supported = (bool(act.evidence_ids)
                         and any(set(act.evidence_ids) <= set(h.evidence_ids) for h in judgment.health_issues)
                         and not grounding._action_mechanism_error(act, rows, sources))
        refs = {act.kb_ref_id, *judgment.kb_adoption.matched_ids(), *judgment.kb_adoption.adopted_rule_ids}
        text = _ATTRIBUTION.sub(lambda m: m.group() if m[1] in refs else "", act.text)
        granted = (act.kind in ("结束会话", "调参数") and act.executor == "DBA"
                   and act.approval == action_policy.GRANTED and not action_policy.approval_conflicts(act))
        step = action_step(text, rows, sources, granted=granted, action=act) if supported else ""
        if not step:
            self.change(path + ".text", act.text or act.to_dict(), "", "处置正文缺少可采用的做法", rows)
            return None
        for op, start, stop, _, _ in SequenceMatcher(None, act.text, step, autojunk=False).get_opcodes():
            if op == "delete":
                self.change(path + ".text", act.text[start:stop], "", "舍弃未证实的附带表述", rows)
        target = act.target
        if act.kind != "调参数" and not grounding.supports_action_target(target, rows):
            target = self.change(path + ".target", target, "", "所引记录未证实完整的目标对象", rows)
        role = act.role if act.role in ("止血", "根治", "优化", "观察", "复查") else ""
        return replace(act, text=step, target=target, kb_conditions=self.conditions(act, path, rows, sources),
                       role=self.change(path + ".role", act.role, role, "未采用的处置分类"),
                       why=self.fact(path + ".why", act.why, rows, sources),
                       verify=self.followup(path + ".verify", act.verify, rows, sources),
                       rollback=self.fact(path + ".rollback", act.rollback, rows, sources),
                       risk_reason=self.fact(path + ".risk_reason", act.risk_reason, rows, sources),
                       risk=self.risk(act, path, rows, sources))

    def conditions(self, act, path, rows, sources):
        from .gate import _condition_parts, _declared_conditions

        entry, hit = kb_policy.resolve_reference(act.kb_ref_id, self.ledger, self.catalog)
        declared = _declared_conditions(entry.meta if entry else {}, None if entry else hit) if act.kb_ref_id else ()
        parts = set(_condition_parts(declared))
        kept = []
        for i, value in enumerate(act.kb_conditions):
            stated = tuple(_condition_parts((value,)))
            if ((stated and parts and set(stated) <= parts)
                    or _verbatim(value, rows, (*sources, *declared))):
                kept.append(value)
            else:
                self.change(f"{path}.kb_conditions[{i}]", value, "", "所引条目或实测未证实该条件", rows)
        return tuple(kept)

    def risk(self, act, path, rows, sources):
        card = act.risk
        if card is None:
            return None
        evidence = replace(act, evidence_ids=tuple(row.id for row in rows))
        level = card.level
        if level not in ("高", "高风险") and not any(_verbatim(label, rows, sources)
                for label in (level + "风险", "风险" + level) if level):
            level = ""
        return replace(card, level=self.change(path + ".risk.level", card.level, level, "未采用的风险分级"),
                       lock_level=self.fact(path + ".risk.lock_level", card.lock_level, rows, sources),
                       rollback_cost=self.fact(path + ".risk.rollback_cost", card.rollback_cost, rows, sources),
                       replication_impact=self.fact(path + ".risk.replication_impact", card.replication_impact, rows, sources),
                       est_duration=self.change(path + ".risk.est_duration", card.est_duration,
                           card.est_duration if grounding.duration_basis(evidence, self.ledger) else "",
                           "耗时估算缺少同类操作的实测依据", rows))


def _append_timeout_ids(ledger, rows, rc, text, path, ids, change_fn):
    used = grounding.root_ids(rc) | set(ids)
    checks = []
    if _lock_rows(rows) and re.search(r"lockwait_timeout|(?:等锁|锁等待)(?:时长)?(?:上限|超时)", text, re.I):
        checks.append(("lockwait_timeout_seconds", "补列已实测的锁等待配置上限"))
    if re.search(r"statement_timeout|(?:单句|语句|查询)(?:执行)?超时", text, re.I):
        checks.append(("statement_timeout_seconds", "补列已实测的单句超时配置上限"))
    for metric, reason in checks:
        for it in ledger.items:
            if it.source == "env.profile" and it.metric == metric and it.kind == "measured" and it.confirmed and it.id not in used:
                ids.append(it.id)
                used.add(it.id)
                change_fn(path + ".evidence_ids", "", it.id, reason, (it,))


def _source_strings(source):
    return (source,) if isinstance(source, str) else tuple(source)


def _verbatim(value, rows, context=()):
    if not value or not grounding.supports_lock_claim(value, rows):
        return False
    text = normalize(value).strip(" 。；;")
    if not text:
        return False
    if grounding.sampled_wait_clause(text, rows):
        return True
    boundary = re.compile(r"(?<![a-z0-9_$])" + re.escape(text) + r"(?![a-z0-9_$])", re.I)
    for source in (*_source_strings(context), *(grounding.item_text(r) for r in rows)):
        normalized = normalize(source)
        for match in boundary.finditer(normalized):
            prefix = re.split(r"[。；;，,\n]", normalized[:match.start()])[-1]
            if not re.search(r"(?:不|无|没|未|不得|禁止|不能|无法|缺乏|需要|尚待|除非|如果)[^，。；;]{0,12}$", prefix):
                return True
    return False


_READ = re.compile(r"复查|观察|检查|核[对查实验]|确认|采集|调取|排查|跟踪|监控|补查|复核|比对|比较|测量|回放|关注|验证|"
                   r"定位(?=[^，。；]{0,45}(?:线程|连接|会话))")
_METHOD = re.compile(r"回收|归还|释放|回滚|提交|断开|终止|结束|关闭|缩短|收短|缩小(?=事务边界)|移出|修正|修复|改写|重写|优化(?:查询|语句|SQL)|删除无业务用途的排序键|"
                     r"建(?:立|联合|复合)?索引|创建|补建|收集|清理(?:掉)?(?:死元组|(?:该|对应|异常|空闲)*连接|异常后端(?!.{0,8}日志))|合并|合批|批量提交|移除|去掉|"
                     r"调[大低小高整]|设置|开启|启用|设为|\b(?:set|create|analy[sz]e|vacuum|rollback|commit)\b", re.I)
# 每段只采用提交中的动作或条件。陈述的事实、审批结果、业务影响及预测必须另有来源。
_CLAIM = re.compile(r"已经|目前|此刻|当前已经|实际(?:上|已)|实测|测得|统计显示|导致|造成|说明|证明|"
                    r"因此|从而|所以|因为|由于|预计|估计|预期|将会|能够|只需|只要|耗时|每秒|"
                    r"(?:已|会|将)(?:经|获|通过|批准|授权|恢复|回到|降|涨|升|回落|影响|失效|中断|停|减少|丢失)|"
                    r"(?:审批|申请)(?:已经?|已被|被)?(?:通过|批准|同意|驳回|拒绝)(?!后|才|方)|"
                    r"(?:会话数|响应时间|吞吐|延迟|耗时|等待者数)(?:回到|降到|降至|恢复|为)|"
                    r"停工|停摆|停产|瘫痪|中断|宕机|售罄|全量切换|全部恢复")
_CONDITION = re.compile(r"^(?:如(?:果)?|若|当|仅当|只有|除非|待|未经|不得|禁止|不要|否则|仅限)|"
                        r"审批|批准|授权|前提|条件|方可|才可|确认后|同意后")
_DEPENDENT = re.compile(r"^(?:据此|因此|所以|随后|再由|才|方可|否则|则|就|届时|之后再)")
_ALTERNATIVES = re.compile(r"(?:逐一|轮流|依次|逐个)(?:尝试|试)")


_ADVICE_DOMAINS = (
    (r"锁|事务|阻塞|连接池|异常后端|异常连接|会话|提交|回滚|连接|请求|异常分支|等待者|等待队列", r"锁|事务|阻塞|lock|transaction|连接"),
    (r"扫描|过滤|查询|语句|索引|排序|重写|sql|计划", r"扫描|查询|语句|索引|排序|sql|scan|plan"),
    (r"清理|死元组|膨胀|统计信息|analy[sz]e|vacuum", r"死元组|膨胀|统计信息|analy[sz]e|vacuum|stale"),
    (r"批量|小事务|提交频次|提交粒度", r"小事务|提交频次|刷盘|日志同步|wal|sql_calls_surge"),
    (r"监控|采样|采集|配置|参数", r"监控|采样|参数|配置|开关|guc|setting"),
    (r"记录|日志", r"日志|保留期|没有记录|缺少记录"),
)
_ATTRIBUTION = re.compile(r"(?:按照?|遵循|依据|参照|根据)\s*(?:规范|案例|手册)?\s*"
                          r"((?:GS|RB|S[0-9]+)-[A-Z0-9]+(?:-[A-Z0-9]+)*)\s*[，,]?\s*")


_SAME_OBSERVATION = re.compile(r"^(?:重新|再|请|继续)?(?:复查|观察|关注|核[查对]|复核)"
                               r"(?:这(?:一|个|项)|该|同一|同一个)?(?:目标|对象|时段|指标|结果|记录|现象|变化|状态)*$")


def _linked_fragment(value, rows, sources):
    if _SAME_OBSERVATION.fullmatch(value):
        return bool(rows)
    if re.fullmatch(r"(?:立即|及时|请|执行|尽快|\s)*(?:commit|rollback)", value, re.I):
        return any(re.search(r"事务|transaction", grounding.item_text(row), re.I) for row in rows)
    if any(grounding.names_object(obj, value) for row in rows for obj in row.objects):
        return True
    facts = " ".join((*sources, *(f"{r.category} {r.source} {grounding.item_text(r)}" for r in rows)))
    if any(re.search(p, value, re.I) and re.search(q, facts, re.I) for p, q in _ADVICE_DOMAINS):
        return True
    return any(grounding.mentions(facts, word) for word in re.findall(r"[a-z][a-z0-9]*_[a-z0-9_]+", value, re.I))


_COORDINATED = re.compile(r"(?<!合)并(?:且|同时)?(?!发|行)|同时|顺便|接着|然后|另(?:外|需)|还要|"
                          r"后(?=(?:请|由|交给|立即|马上|再(?:由|让|请)))")


_ACTION_END = re.compile(
    r"(?:连接(?:池)?|事务(?:边界(?:收短|缩短|缩小)?|持有时间|持锁时间|状态|区间)?|会话(?:号|数)?|进程|线程|后端|行?锁|阻塞(?:链)?|等待(?:者|队列|请求)?|"
    r"数量|指标|占用|区间|时段|记录|日志|原因|状态|请求|影响|风险|代价|范围|回退|分支|提交|回滚|写入|更新|"
    r"索引|排序(?:键|子句)?|列|字段|算子|扫描|查询|语句(?:执行)?|执行计划|统计信息|死元组|粒度|频次|参数|采样|监控|观察|"
    r"验证|复查|恢复|变化|人工(?:执行|操作)|[)）])(?:情况|限额|上限|的变化)?$")


def _mentions_last_object(value, rows, sources):
    if _ACTION_END.search(value):
        return True
    # 模型有时用事务指令的名称表达“提交/回滚”，其作用域仍须来自该动作所挂的事务。
    if re.search(r"\b(?:commit|rollback)$", value, re.I | re.ASCII):
        return any(re.search(r"事务|transaction", grounding.item_text(row), re.I) for row in rows)
    last = re.search(r"[a-z0-9_$.-]+$", value, re.I | re.ASCII)
    if not last:
        return False
    name = last.group()
    return any(grounding.mentions(grounding.item_text(row), name) for row in rows) or any(
        grounding.mentions(source, name) for source in sources)


_RECORDED_GRANT = re.compile(r"(?:业务|变更)?审批(?:已经|已)?(?:通过|获准|批准)")
_SHARED_OBJECT_CHECK = re.compile(r"(?:先)?(?:请|由)?(?:(?:应用|业务|运维)(?:侧|方|负责人)?|"
                                  r"[\u3400-\u9fff]{0,8}服务(?:端|方))"
                                  r"(?:核对|核实|确认)")
_TRANSACTION_HISTORY = re.compile(r"(?<=事务)[（(]((?:下单|执行|订单|语句|事务|数据|操作|业务|写入|修改|更新){1,5}"
                                  r"后(?:一直|仍然?|始终|尚|持续)?未(?:及时)?提交(?:事务)?)[)）]")


def _action_fragment(value, rows, sources, granted=False):
    if not grounding.supports_lock_claim(value, rows):
        return False
    if _verbatim(value, rows, sources):
        return True
    other_claims = _RECORDED_GRANT.sub("", value) if granted else value
    if _CLAIM.search(other_claims) or grounding.ungrounded_number(value, rows, " ".join(sources)):
        return False
    parts = list(filter(None, _COORDINATED.split(value)))
    for part in parts:
        if len(parts) > 1 and _SHARED_OBJECT_CHECK.fullmatch(part):
            continue
        if (len(parts) > 1 and part.startswith("把") and part.endswith("的事务改为语句执行")
                and _linked_fragment(part, rows, sources)):
            continue
        if (_CONDITION.search(part) or re.fullmatch(r"(?:该步)?(?:需|请|由)?人工(?:执行|操作)", part)
                or re.fullmatch(r"(?:先)?(?:与|由|经)?业务(?:方|负责人)?确认(?:可(?:以)?断开)?", part)):
            continue
        method = _METHOD.search(guc_policy.without_column_assignments(part)) or grounding._DESCRIBED_INDEX.search(part)
        if method and not _selected_step(_METHOD.pattern, part) and _linked_fragment(part, rows, sources):
            continue
        if not ((method or _READ.search(part))
                and _linked_fragment(part, rows, sources) and _mentions_last_object(part, rows, sources)):
            return False
    return True


_PURPOSE = re.compile(r"(?:以便|从而|进而|(?:以|来)(?=恢复|降低|减少|节省|提升|解除|避免|防止))")
_AFTER_UNLOCK = re.compile(r"^(?:释放(?:其持有的|该事务的|该)?(?:行锁|写锁|锁)?|事务结束|回滚(?:该)?事务|"
                           r"提交(?:该)?事务|回收(?:该)?连接)后\s*(.+)$")
_FUTURE_PROGRESS = re.compile(r"(?:即可|即能|即|便可|就能|就可(?:以)?|可以|能够|将(?:会)?|会|随即)"
                              r"(?:继续(?:执行|更新|处理)?|恢复(?:正常|服务|执行|更新)?|完成|解除阻塞|消失)"
                              r"(?:、[^，。；]{1,24}恢复)?$")
_RELEASE = re.compile(r"释放(?:(?:其|它|该事务)持有的|其对|对)?\s*")
_PENDING_UPDATE = re.compile(r"^(?:已经?|业已)完成(?:了)?\s*(?:update|更新)(?:\s+" + grounding._TABLE +
                             r")?\s*(?:却|但仍?|仍然?)?未提交(?:事务)?$", re.I | re.ASCII)
_BOUNDARY_COMMIT = re.compile(r"\bupdate\b[^，,。；;]{0,120}?(?:之?后|完毕)(?:应|须|必须|就|即|要|当|该|\s)*"
                              r"(?:立即|马上|立刻)\s*(?:commit\s*)?(?:提交(?:事务)?|commit)", re.I | re.ASCII)
_PAST_SUBMISSION = re.compile(r"^(?:这(?:是|样)|此举|该(?:做法|操作)).{0,14}(?:不丢(?:失)?|不会(?:丢失|影响))"
                              r"已提交(?:的)?(?:业务|事务|数据)$")


def _transaction_intro(value, rows, sources, granted):
    intro, mark, explanation = value.partition("：")
    if not mark or not intro.endswith("事务边界") or not _action_fragment(intro, rows, sources, granted):
        return ""
    if not re.match(r"确认|排查|针对", explanation) or not re.search(r"漏|未(?:能|及时)?(?:提交|结束|回滚)", explanation):
        return ""
    if _CONDITION.search(explanation) or _DISRUPTIVE.search(guc_policy.without_column_assignments(explanation)):
        return ""
    return intro


def _predicted_unlock_effect(value):
    future = _AFTER_UNLOCK.fullmatch(value)
    # 独立的效果预测可以删，附带的操作、条件和核查不能当作预测一并删掉。
    return bool(future and _FUTURE_PROGRESS.search(future[1]) and not
                (_METHOD.search(future[1]) or _READ.search(future[1]) or _CONDITION.search(future[1])))


def _named_lock_release(value):
    verb = _RELEASE.match(value)
    return bool(verb and any(scope.fullmatch(value[verb.end():]) for scope in (grounding._ROW_LOCK, grounding._TABLE_LOCK)))


def _unverified_release_scope(value, rows, sources):
    release, sep, consequence = value.partition("、")
    if (sep and consequence.startswith("解除") and not (_METHOD.search(consequence) or _READ.search(consequence)
            or _CONDITION.search(consequence))):
        value = release
    if _named_lock_release(value):
        # 原 SQL 的 WHERE 条件不是锁粒度或具体行的采样。
        return not grounding.supports_lock_claim(value, rows)
    return (bool(re.fullmatch(r"释放(?:其)?对(?:事务号|事务ID|transactionid)的持有", value, re.I))
            and not _verbatim(value, rows, sources))


def _unverified_commit_boundary(value, rows):
    match = _BOUNDARY_COMMIT.search(value)
    if not match or re.match(r"\s*(?:/|或(?:者)?)\s*(?:回滚|rollback)", value[match.end():], re.I):
        return False
    if re.search(r"(?:核查|核对|排查|检查|确认)[^，。；]{0,20}是否(?:在)?\s*$", value[:match.start()]):
        return False
    # 具体提交点只有本应用的实测边界可作证，不能借用历史案例的做法。
    return not _verbatim(value, [r for r in rows if r.source.startswith("app.")])


def _selected_index_specs(action, rows):
    if action and action.kind == "建索引" and action.executor == "DBA":
        for spec in grounding.proposed_indexes(action.text):
            if spec["table"].lower() == action.target.lower() and grounding._index_columns_observed(spec, rows):
                yield spec


def _index_before_description(value, index_specs):
    for spec in index_specs:
        proposal = spec.group()
        if not value.startswith(proposal):
            continue
        detail = value[len(proposal):]
        if (detail.startswith(("：", ":", "让", "使", "以", "从而")) and not detail.startswith("以后") and not _METHOD.search(detail)
                and not _READ.search(detail) and not _CONDITION.search(detail) and not _DISRUPTIVE.search(detail)):
            return proposal
    return ""


def _before_effect(value, rows, sources, granted, index_specs=()):
    proposal = _index_before_description(value, index_specs)
    if proposal:
        return proposal
    release = re.search(r"(?:(?:以便|从而|以|来|并)|(?<=回滚)|(?<=提交))(?=释放)", value)
    if release and _named_lock_release(value[release.end():]):
        action = value[:release.start()]
        if (not grounding.supports_lock_claim(value, rows) and _selected_step(r"回滚|提交|回收|归还", action)
                and _action_fragment(action, rows, sources, granted)):
            return action
        return ""
    purpose = _PURPOSE.search(value)
    if purpose and not _verbatim(value, rows, sources):
        action = value[:purpose.start()]
        if _action_fragment(action, rows, sources, granted):
            return action
    return ""


_PLAN_COMPARISON = re.compile(
    r"(?:请|由)?\s*(?:DBA\s*)?(?:在(?:测试|验证)(?:库|环境)\s*)?(?:对照|比对|比较|复查)\s*"
    r"(?P<table>" + grounding._TABLE + r")\s*(?:(?:候选)?索引前后)?的?执行计划"
    r"(?:与|及|和|、)(?:(?:同一|相同)(?:绑定值|参数)的)?(?:耗时|执行时间|响应时间)$", re.I)


def _plan_comparison(value, action, rows):
    # 比较测量项本身没有声称已经得到比较结果，仍需有同一目标的计划。
    check = _PLAN_COMPARISON.fullmatch(value)
    if not check or not action or action.kind != "复查观察" or action.target.casefold() != check["table"].casefold():
        return False
    return any(row.kind == "measured" and row.confirmed and row.source == "sqltune.plan"
               and row.metric == "observed_plan" and any(obj.casefold() == action.target.casefold() for obj in row.objects)
               for row in rows)


def _typed_action_clause(value, action, rows, index_specs=None):
    if _plan_comparison(value, action, rows):
        return True
    if (not action or _CLAIM.search(value) or _CONDITION.search(value) or grounding._SPECULATION.search(value)
            or grounding.ungrounded_number(value, rows)):
        return False
    if action.kind == "复查观察" and lock_scope.waiter_review_clause(value, rows):
        return True
    if index_specs is None:
        index_specs = _selected_index_specs(action, rows)
    for spec in index_specs:
        if value.removeprefix("再") == spec.group():
            return True
        # 验证是拟进行的操作，不能将测试对象或希望验证的收益写作已有效果。
        if re.fullmatch(r"(?:建议|并|建前|需)?先?在(?:测试|验证)(?:库|环境)中?(?:用真实数据)?验证"
                        r"(?:收益|该索引被选中)?(?:通过)?后?", value):
            return True
    if action.kind == "应用侧处理" and action.executor == "应用侧":
        subject, join, remedy = value.partition("并")
        pid, chains = _app_lock_target(action, rows)
        if (not join or not chains or not _READ.search(subject) or _METHOD.search(subject)
                or not _selected_step(r"回收|归还|回滚", remedy) or not _action_fragment(remedy, rows, ())):
            return False
        recipient = re.sub(r"^(?:通知|联系|请|由)\s*", "", subject.strip())
        named = {v for kind, v in grounding._identities_from_text(remedy) if kind == "pid"}
        if named and pid not in named:
            return False
        for row in chains:
            for app in row.objects:
                if app.isdecimal() or re.fullmatch(grounding._TABLE, app, re.I) or not grounding.names_object(app, value):
                    continue
                role = recipient.replace(app, "", 1).strip()
                if _SHARED_OBJECT_CHECK.fullmatch(role) or re.fullmatch(r"(?:[\u3400-\u9fff]{0,8}服务)?负责人(?:核实|核对|确认)", role):
                    return True
    return False


def _app_lock_target(action, rows):
    if not action or action.kind != "应用侧处理" or action.executor != "应用侧":
        return "", []
    pid = action_policy.session_id(action.target)
    return pid, [r for r in rows if r.source == "triage.lock_chain" and pid in grounding._session_targets("", [r])]


_POOL_RETURN = r"(?:归还(?:到|给)?连接池|归池)"
_END_TRANSACTION = r"(?:回滚|提交)(?:该|当前|未提交的?)?事务"
_POOL_CHOICE = re.compile(r"(?:(?P<first>" + _END_TRANSACTION + r")\s*(?:或(?:者)?|[/／])\s*" + _POOL_RETURN +
                          r"|" + _POOL_RETURN + r"\s*(?:或(?:者)?|[/／])\s*(?P<last>" + _END_TRANSACTION +
                          r"))(?=\s*[）)，,。；;]|$)")
_POOL_END = re.compile(_POOL_RETURN + r"(?:时|后|即|触发)(?:驱动|连接池|已|实际|自动|立即|随即|执行|\s)*"
                       r"(?P<end>提交|回滚)(?:了|该|当前|未提交的?|\s)*事务")


def _observed_pool_endings(rows, chains, pid):
    # 首诊的阻塞源对象依次为会话号、应用名、可用的表和其他会话标识。
    apps = {r.objects[1] for r in chains if r.metric == "root_waiters" and len(r.objects) > 1 and r.objects[1] != "lock"}
    endings = set()
    for row in rows:
        if row.kind != "measured" or not row.confirmed or not apps.intersection(row.objects):
            continue
        sessions = {v for kind, v in grounding._identities(row) if kind == "pid"}
        if sessions and pid not in sessions:
            continue
        for part in re.split(r"[。，,；;\n]", row.summary):
            observed = _POOL_END.search(part)
            if (observed and (row.source.startswith("app.") or re.search(r"(?:应用|连接池)(?:日志|审计)记录", part))
                    and not (grounding._SPECULATION.search(part) or kb_policy._negated(part, observed.start())
                             or re.search(r"建议|待核|是否|假定|未(?:证实|发现|记录|观察到|发生)", part))):
                endings.add(observed["end"])
    return endings


def _pool_choices(text, rows, chains, pid):
    if not _POOL_CHOICE.search(text):
        return text
    endings = _observed_pool_endings(rows, chains, pid)
    def selected(match):
        end = match["first"] or match["last"]
        before = re.split(r"[（(，,。；;]", text[:match.start()])[-1]
        if end[:2] in endings or _CONDITION.search(before) or kb_policy._negated(before, len(before)):
            return match.group()
        return end
    return _POOL_CHOICE.sub(selected, text)


def _app_lock_descriptions(text, action, rows):
    pid, chains = _app_lock_target(action, rows)
    if not chains:
        return text
    text = _pool_choices(text, rows, chains, pid)
    def aside(match):
        content = match[1] or match[2]
        identity, *details = re.split(r"[,，、]", content)
        unconfirmed = (action_policy.session_id(identity) == pid and any(not _verbatim(part, rows) for part in details))
        if ((unconfirmed or not grounding.supports_lock_claim(content, rows)) and not _METHOD.search(content) and not _READ.search(content)
                and not _CONDITION.search(content) and not _GUESS_AFFECTS_ACTION.search(content)):
            return ""
        return match[0]
    text = _ASIDE.sub(aside, text)
    def state_age(match):
        seconds = match[1]
        for row in rows:
            v = row.value
            if (row.source == "confirm.xact_rollback_risk" and isinstance(v, dict) and v.get("state") == "idle in transaction"
                    and pid in (str(v.get("pid")), str(v.get("sessionid"))) and str(v.get("state_sec")) == seconds):
                return match[0]
        return ""
    # 事务开始时间不能作“已空闲多少秒”的定语；只摘掉该定语并保留原回滚动作。
    return re.sub(r"已空闲\s*(\d+(?:\.\d+)?)\s*(?:秒|s)的(?=事务|连接)", state_age, text, flags=re.I)


def _unsupported_holder_timeout(value, action, kept, rows):
    if not _app_lock_target(action, rows)[1] or not kept or "lockwait_timeout" not in value:
        return False
    effect = "不会自动断开"
    return (value.endswith(effect) and not _READ.search(value) and not _CONDITION.search(value)
            and not _METHOD.search(value[:-len(effect)]))


def _kept_sentences(text, rows, sources, granted, action_item):
    # SET 的列赋值列表可含英文逗号。按中文建议分句时保留原 SQL 的后续列。
    parts = re.finditer(r"(?:[^，,。；;\n()（）]|,(?=\s*[a-z_][a-z0-9_$]*\s*=)|[(（][^()（）]*[)）])+[，,。；;\n]*",
                        text, re.I)
    kept = []
    index_specs = tuple(_selected_index_specs(action_item, rows))
    for match in parts:
        clause = match.group()
        value = clause.rstrip("，,。；;\n").strip()
        if not value:
            continue
        # UPDATE 后立即提交是业务边界选择。不能把它的目的“缩短事务”摘出当作另一项处置。
        if _unverified_commit_boundary(value, rows):
            return ""
        if _PENDING_UPDATE.fullmatch(value) and not _verbatim(value, rows):
            continue
        if (_predicted_unlock_effect(value) or _PAST_SUBMISSION.fullmatch(value)
                or _unsupported_holder_timeout(value, action_item, kept, rows)):
            continue
        if _unverified_release_scope(value, rows, sources):
            if _lock_rows(rows) and _selected_step(r"回滚|提交|回收", "".join(kept)):
                continue
            return ""
        if grounding.unsupported_table_lock_count(value, rows):
            # 已有提交/回滚的原操作时，可独立去掉关于释放多少个表锁的后果。
            if (_selected_step(r"回滚|提交", "".join(kept)) and
                    re.fullmatch(r"释放(?:其|该事务)?(?:对|在)?\s*" + grounding._TABLE +
                                 r"(?:表|上|的|持有|\s)*\d+\s*个\s*(?:写|读|行级|表级|行|表)?锁", value, re.I)):
                continue
            return ""
        action = _before_effect(value, rows, sources, granted, index_specs)
        if action:
            kept.append(action + clause[len(clause.rstrip("，,。；;\n")):])
            continue
        if _action_fragment(value, rows, sources, granted) or _typed_action_clause(value, action_item, rows, index_specs):
            kept.append(clause)
        elif (intro := _transaction_intro(value, rows, sources, granted)):
            kept.append(intro + clause[len(clause.rstrip("，,。；;\n")):])
        elif _CONDITION.search(value) or _DEPENDENT.search(value) or _METHOD.search(guc_policy.without_column_assignments(value)):
            return ""
    selected = "".join(kept).strip()
    if not selected or index_specs and not any(spec.group() in selected for spec in index_specs):
        return ""
    if not (_selected_step(_METHOD.pattern, selected) or _selected_step(_READ.pattern, selected)
            or _typed_action_clause(selected.rstrip("。"), action_item, rows, index_specs)):
        return ""
    if text.strip() == selected:
        return selected
    return selected.rstrip("，,；;")


def action_step(text, rows, source, *, granted=False, action=None):
    """保留所选动作的原句，删除独立且无依据的陈述。删去条件会改变动作时整条不采用。"""
    sources = _source_strings(source)
    if not text or not (rows or any(sources)) or grounding._PLACEHOLDER.search(text):
        return ""
    if grounding._EMPTY_DETAIL.fullmatch(text) or _ALTERNATIVES.search(text):
        return ""
    text = _TRANSACTION_HISTORY.sub(lambda m: m[0] if _verbatim(m[1], rows, sources) else "", text)
    text = _app_lock_descriptions(text, action, rows)
    return _kept_sentences(text, rows, sources, granted, action)


_PAREN_COMMA = re.compile(r"\([^()]{1,120}\)|（[^（）]{1,120}）")


def _selected_step(pattern, text):
    from .kb_policy import _negated
    if pattern == _METHOD.pattern:
        text = guc_policy.without_column_assignments(text)
        if any(not _negated(text, m.start()) for m in grounding._DESCRIBED_INDEX.finditer(text)):
            return True
    masked = _PAREN_COMMA.sub(lambda m: m.group().replace(",", " ").replace("，", " "), normalize(text))
    clauses = re.split(r"[。；;，,]|但(?:是)?|改为", masked)
    return any(not _negated(clause, hit.start()) for clause in clauses for hit in re.finditer(pattern, clause, re.I))


_ASIDE = re.compile(r"（([^（）()]*)）|\(([^（）()]*)\)")
_RELIANT = re.compile(r"据此|基于(?:该|此|上述)(?:推断|猜测|判断|假设)|(?:若|如(?:果)?)(?:上述|这一|这一点|该判断)?"
                     r"(?:属实|成立|为真)|因此(?:应|需|请|建议)|若是这样|前述原因")
_GUESS_AFFECTS_ACTION = re.compile(r"根因|主因|前提|风险|代价|安全|审批|权限|可回滚|只读事务|无(?:须|需)(?:核对|确认)|"
                                  r"(?:没有|不会|无|未)(?:影响|涉及|修改|写入|丢失)|"
                                  r"(?:应当?|请|建议|才可|可直接|可以|必须|需要)(?:立即|先|直接)?"
                                  r"(?:断开|结束|重启|清理|回收|删除|回滚|提交|执行|调大|调小)|"
                                  r"(?:是|为|就是)(?:要处置的|该|本次的?)?(?:阻塞源|根会话|目标会话|目标表)")
_DISRUPTIVE = re.compile(r"断开|终止|强杀|结束(?:根|阻塞)?会话|重启|删除|全量清理|"
                         r"\b(?:alter|drop|vacuum|set|kill)\b|调大|调小|全量回滚", re.I)


def detachable_asides(act, root, ledger):
    """只删除独立解释性旁注。主体、前提、风险和依赖该猜测的动作仍须退回。"""
    notes = [m for m in _ASIDE.finditer(act.text)
             if grounding._SPECULATION.match((m[1] or m[2]).strip())]
    if not notes or not root or not act.evidence_ids:
        return act, ()
    for m in notes:
        before = re.split(r"[，,。；;]", act.text[:m.start()])[-1]
        after = act.text[m.end():].lstrip(" ，,。；;")
        if (_GUESS_AFFECTS_ACTION.search(m[0]) or re.search(r"若|如果|仅当|一旦|由于|因为|根据|依据|基于|对象是|风险为", before)
                or re.match(r"时|则|才|就|因此|所以|据此|成立后|属实后", after)):
            return act, ()
    rest = act.text
    for m in reversed(notes):
        rest = rest[:m.start()] + rest[m.end():]
    if (grounding._SPECULATION.search(rest) or _RELIANT.search("。".join((rest, act.why, act.verify,
                                                                        act.rollback, act.risk_reason)))):
        return act, ()
    cleaned = replace(act, text=rest)
    rows = grounding.entries(root.evidence_ids + root.confirm_check.all_ids() + act.evidence_ids, ledger)
    named = any(grounding.names_object(obj, rest) for row in rows for obj in row.objects)
    lock_step = (_lock_rows(rows) and _selected_step(r"提交|回滚|回收|归还", rest)
                 and (named or re.search(r"持锁(?:事务|连接)|阻塞源|根会话", rest)))
    if not lock_step and not (named and action_step(rest, rows, "")):
        return act, ()
    disruptive = _DISRUPTIVE.findall(rest)
    if disruptive and not _verbatim(rest, rows):
        measured_disconnect = (all(re.fullmatch(r"断开|终止|结束(?:根|阻塞)?会话", op) for op in disruptive)
                               and any(row.source == "confirm.xact_rollback_risk" for row in rows))
        if not (named and measured_disconnect and re.search(r"核对|业务确认|审批", rest)):
            return act, ()
    if grounding.action_scope_error(cleaned, root, ledger):
        return act, ()
    return cleaned, tuple(m[1] or m[2] for m in notes)


def _lock_rows(rows):
    return any(r.category in ("lock", "lockwait") or r.source == "triage.lock_chain" for r in rows)


_CHANGE_TYPES = {"DDL": r"ddl|结构|索引", "统计/回收更新": r"统计|analyze|vacuum", "GUC 参数变化": r"GUC|参数|配置"}


def change_coverage(ledger):
    for item in ledger.items:
        if item.source == "triage.changes" and item.kind == "measured" and item.confirmed:
            missing = tuple(label for label in _CHANGE_TYPES if label + "未取数" in item.summary)
            if missing:
                return item, missing
    return None, ()


def _trace_coverage(m, trace):
    item, missing = change_coverage(m.ledger)
    if not item:
        return trace
    kept = []
    for i, ex in enumerate(trace.excluded):
        subject = ex.hypothesis
        types = {label for label, pattern in _CHANGE_TYPES.items() if re.search(pattern, subject, re.I)}
        if set(missing).intersection(types) or (not types and re.search(r"变更|改动|发布|上线", subject)):
            m.change(f"investigation_trace.excluded[{i}]", ex.to_dict(), "", "变更采集未覆盖该排除结论", (item,))
        else:
            kept.append(ex)
    return replace(trace, excluded=tuple(kept))


def measured_targets(rows):
    kinds = {"lock": "lockwait", "lockwait": "lockwait", "topsql": "topsql", "sql_delta": "topsql"}
    return tuple(FollowupItem(kinds[row.category], row.objects[0], row.metric, row.value) for row in rows
                 if row.category in kinds and row.objects and row.kind == "measured" and row.confirmed)


def matches_target(target, measured):
    if (target.kind, target.baseline_metric, target.baseline_value) != (
            measured.kind, measured.baseline_metric, measured.baseline_value):
        return False
    if target.target == measured.target:
        return True
    pid = action_policy.session_id(target.target)
    return bool(target.kind == "lockwait" and pid and pid == action_policy.session_id(measured.target))


def _submitted_targets(m, targets, rows):
    observed = measured_targets(rows)
    kept = []
    for i, target in enumerate(targets):
        if any(matches_target(target, sample) for sample in observed):
            kept.append(target)
        else:
            m.change(f"followups[{i}]", target.to_dict(), "", "复查对象、指标或原值不符合同一实测记录", rows)
    return tuple(kept)


def normalize_material(judgment, ledger, catalog=None, *, env_version="", today=""):
    m = Material(ledger, catalog, env_version, today)
    context = " ".join((judgment.data_interpretation, judgment.mechanism_notes,
                        *(a.text + " " + a.why for a in judgment.actions)))
    candidates = {g["candidate_id"]: g for g in candidate_causes(ledger.items, query_text=ledger.query_text,
                                                                  eval_window=ledger.eval_window)}
    selected_roots = judgment.confirmed_root_causes()
    if judgment.status not in ("confirmed", "potential") and selected_roots:
        m.change("root_causes", [root.to_dict() for root in selected_roots], "", "非确证结论不采用根因")
        selected_roots = ()
    potential = judgment.status == "potential"
    roots = tuple(m.root(rc, n, context, candidates, potential=potential) for n, rc in enumerate(selected_roots))
    by_ids = tuple(eid for r in roots for eid in r.evidence_ids + r.confirm_check.all_ids())
    rows = grounding.entries(by_ids if roots else ledger.measured_confirmed_ids(), ledger)
    kb = judgment.kb_adoption
    reason_rows = grounding.entries(kb.rejected_precedent_evidence_ids, ledger)
    sources = kb_policy.action_sources(None, kb, ledger, catalog, env_version, today)
    kb = replace(kb, precedent_note=m.fact("kb_adoption.precedent_note", kb.precedent_note, rows, sources),
                 not_adopted_reason=m.fact("kb_adoption.not_adopted_reason", kb.not_adopted_reason, reason_rows),
                 defect_verdict=m.fact("kb_adoption.defect_verdict", kb.defect_verdict, rows, sources))
    actions = tuple(a for n, act in enumerate(judgment.actions) if (a := m.action(act, n, roots, judgment)))
    changes = dict(root_causes=roots, root_cause=roots[0] if len(roots) == 1 else None,
                   investigation_trace=_trace_coverage(m, judgment.investigation_trace),
                   secondary_cause=None, kb_adoption=kb, actions=actions, followups=_submitted_targets(m, judgment.followups, rows))
    secondary = judgment.secondary_cause
    if secondary and secondary.contribution_pct is not None:
        evidence = grounding.entries(secondary.evidence_ids + secondary.confirm_check.magnitude_ids, ledger)
        if all(i.contribution_pct != secondary.contribution_pct for i in evidence):
            m.change("secondary_cause.contribution_pct", secondary.contribution_pct, "", "所引来源未证实该占比", evidence)
    for field in ("data_interpretation", "mechanism_notes", "followup_prompt"):
        changes[field] = m.fact(field, getattr(judgment, field), rows, m.environment)
    changes["facts"], notes = relayed_facts.normalize(judgment.facts)
    for field, original, reason in notes:
        m.change(field, original, "", reason)
    changes.update(_status_material(m, judgment, rows))
    return replace(judgment, **changes), tuple(m.changes)


def _status_material(m, judgment, rows):
    status = judgment.status
    observations = []
    for i, obs in enumerate(judgment.observations):
        if (status in ("healthy", "issues_found") and len(observations) < 5 and
                any(_verbatim(obs.metric, [it]) and _verbatim(obs.value, [it]) for it in rows)):
            observations.append(replace(obs, note=m.fact(f"observations[{i}].note", obs.note, rows)))
        else:
            m.change(f"observations[{i}]", obs.to_dict(), "", "诊断无关或未测得的观察不进正文")
    fields = dict(observations=tuple(observations))
    if status == "inconclusive":
        inc = judgment.inconclusive
        if inc:
            limits = (*m.ledger.skipped_items, *m.ledger.reliability_warnings)
            steps = ((*limits, WINDOW_FOLLOWUP, LOCK_HISTORY_FOLLOWUP, LOCK_HISTORY_NO_FLUSH_FOLLOWUP)
                     if any(it.source in HISTORY_COVERAGE_SOURCES for it in rows) else limits)
            fields["inconclusive"] = replace(inc,
                confirmed_so_far=m.fact("inconclusive.confirmed_so_far", inc.confirmed_so_far, rows, limits),
                missing_evidence=m.fact("inconclusive.missing_evidence", inc.missing_evidence, rows,
                                        (*limits, normal_metrics.MISSING)),
                next_step=m.followup("inconclusive.next_step", inc.next_step, rows, steps))
        if judgment.actions:
            m.change("actions", [a.to_dict() for a in judgment.actions], "", "缺证时不采用处置建议")
            fields["actions"] = ()
    elif status == "db_normal" and judgment.db_normal is None and m.ledger.stop_code == "STOP_DB_NORMAL":
        # 只用此刻 / 所问时段的已证实实测,累计榜不充数;一条都没有时关键指标写明缺什么
        fields["db_normal"] = DbNormalInfo("本次采样范围内未观察到数据库侧瓶颈。", normal_metrics.key_metrics(rows))
    elif status == "db_normal" and judgment.db_normal:
        dn = judgment.db_normal
        metrics = tuple(s for i, v in enumerate(dn.key_metrics)
                        if (s := m.fact(f"db_normal.key_metrics[{i}]", v, rows, (normal_metrics.MISSING,))))
        fields["db_normal"] = replace(dn, summary=m.fact("db_normal.summary", dn.summary, rows), key_metrics=metrics,
                                      handoff_direction=m.followup("db_normal.handoff_direction", dn.handoff_direction, rows))
    elif status == "issues_found":
        fields["health_issues"] = tuple(_health_issue(m, issue, i) for i, issue in enumerate(judgment.health_issues))
    return fields


def _health_issue(m, issue, index):
    rows = grounding.entries(issue.evidence_ids, m.ledger)
    path = f"health_issues[{index}]"
    # 旧式巡检条目仅展示已选证据对应的复查。变更处置走完整的建议字段校验。
    step = action_step(issue.action, rows, ())
    if not _READ.search(step) or _METHOD.search(step) or grounding._named_facts(step, rows):
        step = ""
    return replace(issue, title=m.fact(path + ".title", issue.title, rows),
                   impact=m.fact(path + ".impact", issue.impact, rows),
                   action=m.change(path + ".action", issue.action, step, "处置须关联实测并通过建议字段校验", rows))
