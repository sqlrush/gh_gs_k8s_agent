"""写作投影里与结论状态相关的部分(从 corrections.py 拆出,v1.7.0):观察项、缺证三项、数据库侧正常、巡检异常。

健康问题(issues_found)的处置:原来只收「复查 / 确认」类步骤;健康检查自己给出的处置原文、点名所引发现对象的处置、
带人工确认前置条件的高风险动作,由 health_disposal 核对后原样采用(v1.7.0)。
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
    return fields


def _health_issue(m, issue, index):
    rows = grounding.entries(issue.evidence_ids, m.ledger)
    path = f"health_issues[{index}]"
    # 健康检查给的处置原文、点名所引发现对象的处置、带前置条件的高风险动作原样采用(v1.7.0);
    # 其余仍只展示已选证据对应的复查,变更处置走完整的建议字段校验。
    if health_disposal.accepted(issue.action, rows):
        step = issue.action
    else:
        step = action_step(issue.action, rows, ())
        if not _READ.search(step) or _METHOD.search(step) or grounding._named_facts(step, rows):
            step = ""
    return replace(issue, title=m.fact(path + ".title", issue.title, rows),
                   impact=m.fact(path + ".impact", issue.impact, rows),
                   action=m.change(path + ".action", issue.action, step, "处置须关联实测并通过建议字段校验", rows))
