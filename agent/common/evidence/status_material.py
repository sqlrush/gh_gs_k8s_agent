"""写作投影里与结论状态相关的部分(从 corrections.py 拆出,v1.7.0):观察项、缺证三项、数据库侧正常、巡检异常。

健康问题(issues_found)的处置:原来只收「复查 / 确认」类步骤;健康检查自己给出的处置原文、点名所引发现对象的处置、
带人工确认前置条件的高风险动作,由 health_disposal 核对后原样采用(v1.7.0)。
v1.7.8:结束会话只差「由 DBA」的补上(修正说明里记补了什么,原文不列进「不要照写」);对不上的分句逐句去掉、
合格部分照用(去掉的分句列进素材的未采用原文,交给写作者衔接);巡检里只由带表态模板的发现触发的混淆对,
由程序把表态补进 data_interpretation(inspect_gate.auto_pair_notes,证据门同一套判断)。
"""
from __future__ import annotations

from dataclasses import replace

from ..triage import normal_metrics
from ..triage.assessment import (
    HISTORY_COVERAGE_SOURCES, LOCK_HISTORY_FOLLOWUP, LOCK_HISTORY_NO_FLUSH_FOLLOWUP, WINDOW_FOLLOWUP,
)
from . import grounding, health_disposal
from .corrections import _METHOD, _READ, _verbatim, action_step
from .schema import DbNormalInfo


def status_material(m, judgment, rows):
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
        notes = _pair_notes(m, judgment, rows)
        if notes:
            fields["data_interpretation"] = notes
    return fields


PAIR_REASON = "补上混淆对的表态（由所引健康发现本身的含义写出）"


def _pair_notes(m, judgment, rows) -> str:
    """巡检里只由带表态模板的发现触发、模型没表态的混淆对:表态接在(过了核对的)数据解读后面。"""
    from .inspect_gate import auto_pair_notes
    notes = auto_pair_notes(m.ledger, judgment)
    if not notes:
        return ""
    base = judgment.data_interpretation
    kept = base if not base or _verbatim(base, rows, m.environment) else ""
    added = "；".join(notes.values())
    m.change("data_interpretation", "", added, PAIR_REASON)
    return "；".join(x for x in (kept, added) if x)


def _adopted(m, action, rows, field):
    """按健康问题的处置写法采用(v1.7.0),补「由 DBA」、逐句取舍之后(v1.7.8);采用不了返回 None。"""
    text = health_disposal.with_dba(action, rows)
    kept, dropped = health_disposal.trimmed(text, rows)
    if not kept or not health_disposal.accepted(kept, rows):
        return None
    if text != action:
        m.change(field, "", health_disposal.DBA_CLAUSE, health_disposal.DBA_REASON, rows)
    for clause in dropped:
        m.change(field, clause, "", health_disposal.TRIMMED_REASON, rows)
    return kept


def _health_issue(m, issue, index):
    rows = grounding.entries(issue.evidence_ids, m.ledger)
    path = f"health_issues[{index}]"
    # 健康检查给的处置原文、点名所引发现对象的处置、带前置条件的高风险动作原样采用(v1.7.0);
    # 其余仍只展示已选证据对应的复查,变更处置走完整的建议字段校验。
    step = _adopted(m, issue.action, rows, path + ".action")
    if step is None:
        step = action_step(issue.action, rows, ())
        if not _READ.search(step) or _METHOD.search(step) or grounding._named_facts(step, rows):
            step = ""
        step = m.change(path + ".action", issue.action, step, "处置须关联实测并通过建议字段校验", rows)
    return replace(issue, title=m.fact(path + ".title", issue.title, rows),
                   impact=m.fact(path + ".impact", issue.impact, rows), action=step)
