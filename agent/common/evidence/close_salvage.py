"""收口最后一道(v1.7.8):把没过核对的部分去掉再核对,不把整份分析换成「还不能确定根因」。

起因:截止前剩的时间不够再改一次、或修正机会用完时,模型交的已确证根因与实测常常都对(序列落后于表最大键值、
全局索引不可用),退回项只是知识库先例的说明写法、某一条处置的写法。原来的收口(DefectCloseOut → potential_fallback
→ precedent_waiver)只在退回项全是「先例没采用」时放行,混了别的规则就整份降级,已取到的读数、机理和处置全丢,
用户拿到的是一段「当前还不能确定根因」的通用短答。

做法:只删不加,每一步都重新过证据门。
1. 知识库采用说明换成中性写法:不声明匹配先例,原说明保留;还要求采用或反证的高分先例记成「关系尚未核清」
   (与 precedent_waiver 同一机制),证据门点名必须采用的适用规范照它的要求记为采用(规范的禁止条款与必做操作照旧核对);
2. 处置逐条单独过证据门,没过的那条不采用;
3. 有几个根因时,逐个单独过证据门,没过的那个连同挂在它上面的处置不采用;
4. 先按提交的状态试,不过再按潜在根因试(已确证凑不齐四条件时)。
仍不过的返回 None,调用方照旧按「还不能确定根因」收口。结构类(gate1)退回项不会因删减而消失,这类判断照旧降级;
有伪造类(gate5:引了不存在的实测、候选或知识条目)退回项的判断不挽救,整份照旧降级 —— 删掉伪造的那一处,
其余部分也不再可信。
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Iterable, Sequence, Tuple

from . import kb_policy
from .schema import ROOTED_STATUSES, KbAdoption, StructuredJudgment

SALVAGE_NOTE = "已去掉没过核对的部分（见修正记录）后收口：%s。"
NEUTRAL_KB_NOTE = "本次未采用知识库先例"
DROPPED_ACTION = "收口时这条处置没过核对，未采用"
DROPPED_ROOT = "收口时这个根因没过核对，未采用"
REPAIRED_ACTION = "收口时这条处置没过核对，改为按所引实测写的复查做法"
LOWERED_SEVERITY = "收口时级别按所引实测的定级依据取较低的 %s"
REPAIR_FIELDS = (".action", ".severity")
_SEVERITY_ORDER = ("P0", "P1", "P2")
MAX_HEALTH_ROUNDS = 4
KB_NEUTRAL_REASON = "收口时知识库采用说明没过核对，改为不声明匹配先例"
_RULE_REQUIRED = re.compile(r"^请采用规范 (\S+) 或")


def _violations(result) -> Tuple:
    return tuple(getattr(result, "violations", ()) or ())


def _touches(violations: Iterable, prefix: str) -> bool:
    return any(str(v.field).startswith(prefix) for v in violations)


def _kb_trouble(violations: Sequence) -> bool:
    return any(str(v.field).startswith("kb_adoption") or str(v.rule).startswith(("gate4.precedent", "gate4.refutation",
                                                                                  "gate4.inapplicable", "gate4.rule_not_adopted"))
               for v in violations)


def _lower(claimed: str, prefilled: str) -> str:
    """两个申报级别里较低(较轻)的那个;认不出的按 P2。"""
    known = [lv for lv in (claimed, prefilled) if lv in _SEVERITY_ORDER]
    return max(known, key=_SEVERITY_ORDER.index) if known else "P2"


def _forged(violations: Sequence) -> bool:
    return any(str(v.rule).startswith("gate5.") for v in violations)


def _required_rules(violations: Sequence) -> Tuple[str, ...]:
    out = []
    for v in violations:
        if v.rule == "gate4.rule_not_adopted":
            m = _RULE_REQUIRED.match(str(v.message))
            if m:
                out.append(m.group(1))
    return tuple(out)


def _neutral_kb(kb: KbAdoption, violations: Sequence) -> KbAdoption:
    """不声明匹配先例、不引反证编号;原说明照留(给写作看先例核对到哪一步),证据门点名的适用规范记为采用。"""
    rules = tuple(dict.fromkeys((*kb.adopted_rule_ids, *_required_rules(violations))))
    note = kb.precedent_note.strip() or NEUTRAL_KB_NOTE
    return KbAdoption(precedent_note=note, adopted_rule_ids=rules)


class _Run:
    """一次收口挽救:持有台账与核对上下文,累积修正记录与「关系尚未核清」的先例。"""

    def __init__(self, ledger, prepare, corrections, context):
        self.ledger = ledger
        self.prepare = prepare
        self.notes = list(corrections)
        self.context = context
        self.waived: Tuple[str, ...] = ()
        self.stripped: list = []

    def check(self, judgment: StructuredJudgment, notes=None):
        result = self.prepare(self.ledger, judgment, initial_corrections=tuple(self.notes if notes is None else notes),
                              waived_precedents=self.waived, **self.context)
        self.waived = tuple(dict.fromkeys((*self.waived, *kb_policy.pending_precedents(_violations(result.result)))))
        return result

    def note(self, field, old, reason, ids=()):
        from .submission import _note
        self.notes.append(_note(field, old, "", reason, ids))

    def neutralize(self, j: StructuredJudgment, violations) -> StructuredJudgment:
        if not _kb_trouble(violations):
            return j
        self.note("kb_adoption", j.kb_adoption.to_dict(), KB_NEUTRAL_REASON)
        self.stripped.append("知识库采用说明")
        return replace(j, kb_adoption=_neutral_kb(j.kb_adoption, violations))

    def keep_roots(self, j: StructuredJudgment) -> StructuredJudgment:
        roots = j.root_causes
        if len(roots) < 2:
            return j
        kept = []
        for root in roots:
            alone = replace(j, root_causes=(root,), root_cause=None, secondary_cause=None,
                            actions=tuple(a for a in j.actions if a.root_cause_id in ("", root.id)))
            if _touches(_violations(self.check(alone).result), "root_causes[0]"):
                self.note("root_causes[%s]" % (root.id or root.title), root.to_dict(), DROPPED_ROOT, root.evidence_ids)
                continue
            kept.append(root)
        if not kept or len(kept) == len(roots):
            return j
        self.stripped.append("%d 个根因" % (len(roots) - len(kept)))
        ids = {r.id for r in kept}
        return replace(j, root_causes=tuple(kept), root_cause=None, secondary_cause=None,
                       actions=tuple(a for a in j.actions if not a.root_cause_id or a.root_cause_id in ids))

    def keep_actions(self, j: StructuredJudgment) -> StructuredJudgment:
        if not j.actions:
            return j
        kept = []
        for i, act in enumerate(j.actions):
            alone = replace(j, actions=(act,))
            if _touches(_violations(self.check(alone).result), "actions[0]"):
                self.note("actions[%d]" % i, act.to_dict(), DROPPED_ACTION, act.evidence_ids)
                continue
            kept.append(act)
        if len(kept) == len(j.actions):
            return j
        self.stripped.append("%d 条处置" % (len(j.actions) - len(kept)))
        return replace(j, actions=tuple(kept))

    def _health_touched(self, j: StructuredJudgment, issues, fields=(".action",)) -> Tuple[int, ...]:
        """按 issues 换上巡检异常后过证据门,fields 有退回项的那几条的下标。"""
        found = _violations(self.check(replace(j, health_issues=tuple(issues))).result)
        return tuple(i for i in range(len(issues)) if any(_touches(found, "health_issues[%d]%s" % (i, f)) for f in fields))

    def _finding_of(self, issue):
        """(所引的健康检查发现, 发现代码, 对象说法);所引编号台账里都没有时为 None。"""
        from ..inspect import submit_block
        by_id = self.ledger.by_id()
        cited = [by_id[e] for e in issue.evidence_ids if e in by_id]
        item = next((it for it in cited if submit_block._CODE.search(str(it.summary or ""))), cited[0] if cited else None)
        if item is None:
            return None
        found = submit_block._CODE.search(str(item.summary or ""))
        code = issue.exemption_code or (found.group(1) if found else "")
        return item, code, "、".join(o for o in item.objects if o) or "实例"

    def _capped(self, issue):
        """级别取模型申报与预填(submit_block._level:有此刻正在发生 / 正在恶化依据的才是 P1)的较低者。"""
        from ..inspect import submit_block
        got = self._finding_of(issue)
        return issue.severity if got is None else _lower(issue.severity, submit_block._level(got[0], self.ledger.by_id()))

    def _health_options(self, issue):
        """处置没过核对的那条异常的换法(与预填块同一套候选:submit_block._actions,按台账实测写的处置原话与复查写法),
        级别见 _capped;P0/P1 的写法都过不了(要求「动作 + 对象 + 命令」)时降到 P2 再试。"""
        from ..inspect import submit_block
        got = self._finding_of(issue)
        if got is None:
            return
        item, code, objects = got
        level = self._capped(issue)
        for severity in dict.fromkeys((level, *(("P2",) if level in ("P0", "P1") else ()))):
            for action in submit_block._actions(item, objects, code):
                if action != issue.action:
                    yield replace(issue, action=action, severity=severity)

    def keep_health(self, j: StructuredJudgment) -> StructuredJudgment:
        """巡检异常:处置没过核对的(写作投影整条采用不了的,交来的判断里已是空串、证据门报「缺少对应的有效建议」),
        换成按台账实测写的合格处置(见 _health_options,级别只降不升);找不到合格写法的,这条异常的处置清空
        (异常本身与读数保留)。别的异常的硬退回项会让证据门提前返回、不做写作投影那一步的核对,所以按整份判断
        逐轮核对:每轮给仍有退回项的各条换下一个候选,直到都过或候选用完。"""
        if not j.health_issues:
            return j
        original, issues = tuple(j.health_issues), list(j.health_issues)
        if not self._health_touched(j, issues):
            return j
        # 要换处置写法时,各条的级别都按所引实测的定级依据封顶(只降不升,模型多报的 P0 不带进收口)
        issues = [replace(x, severity=self._capped(x)) for x in issues]
        options = {}
        for _ in range(MAX_HEALTH_ROUNDS):
            bad = self._health_touched(j, issues)
            if not bad:
                break
            for i in bad:
                chosen = None
                for fixed in options.setdefault(i, self._health_options(original[i])):
                    trial = issues[:i] + [fixed] + issues[i + 1:]
                    if i not in self._health_touched(j, trial, REPAIR_FIELDS):
                        chosen = fixed
                        break
                issues[i] = chosen or replace(original[i], action="")
        return self._health_noted(j, original, issues)

    def _health_noted(self, j: StructuredJudgment, original, issues) -> StructuredJudgment:
        repaired = cleared = 0
        for i, (old, new) in enumerate(zip(original, issues)):
            if new.severity != old.severity:
                self.note("health_issues[%d].severity" % i, old.severity, LOWERED_SEVERITY % new.severity,
                          old.evidence_ids)
            if new.action == old.action:
                continue
            if new.action:
                repaired += 1
                self.note("health_issues[%d].action" % i, old.action, REPAIRED_ACTION, old.evidence_ids)
            elif old.action:
                cleared += 1
                self.note("health_issues[%d].action" % i, old.action, DROPPED_ACTION, old.evidence_ids)
        if not (cleared or repaired) and tuple(issues) == original:
            return j
        self.stripped += (["%d 条异常的处置改为复查写法" % repaired] if repaired else []) + (
            ["%d 条异常的处置" % cleared] if cleared else [])
        return replace(j, health_issues=tuple(issues))


def salvage(ledger, judgment, corrections=(), *, prepare, as_potential=None, env_profile=None, catalog=None):
    """按退回项去掉出错的部分后重新过证据门;过了返回 Submission(修正记录里写明去掉了什么),否则 None。

    prepare:submission.prepare_submission(由调用方传入,免得循环引用);as_potential:submission._as_potential。
    只处理有根因的判断与巡检的异常结论,其余状态返回 None。"""
    if not isinstance(judgment, StructuredJudgment) or judgment.status not in (*ROOTED_STATUSES, "issues_found"):
        return None
    context = dict(env_profile=env_profile, catalog=catalog)
    tries = [judgment]
    potential = as_potential(judgment, ledger) if as_potential else None
    if potential is not None:
        tries.append(potential)
    for candidate in tries:
        run = _Run(ledger, prepare, corrections, context)
        first = run.check(candidate)
        if first.result.ok:
            return first
        if _forged(_violations(first.result)):
            return None
        j = run.neutralize(candidate, _violations(first.result))
        j = run.keep_roots(j)
        j = run.keep_actions(j)
        j = run.keep_health(j)
        if not run.stripped and j is candidate and not run.waived:
            continue
        from .submission import _note
        summary = "、".join(run.stripped) or "未说清区别的知识库先例"
        final = run.check(j, notes=(*run.notes, _note("judgment", "", "", SALVAGE_NOTE % summary)))
        if final.result.ok:
            return final
    return None
