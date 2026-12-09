"""L5(哪类算子在占内存)的取数顺序 —— 每一步有数据就停,都不依赖改数据库参数。

2026-12-01 v1.5.5 缘由:现场 resource_track_level=query、生产参数固定,WLM 算子级永远是空的;原来 L5 直接写
「这一项无法查询(要 resource_track_level=operator)」,模型据此把「改参数」当成首要建议。现在:

    此刻(snapshot):WLM 算子级 → 按会话拆内存上下文(opsnap)→ SQL 的排序 / 哈希连接统计 + 执行计划推断(opinfer)
    事后(history) :WLM 算子级历史 → SQL 的排序 / 哈希连接统计 + 执行计划推断 → 只对 L4 的 SQL 做执行计划推断

都取不到时把各步原因合成一句(「无法查询的部分」里只出现一次)。WLM 因参数取值没有数据的事实不在这里说 ——
报告末尾的附注单独说一次(report.py),不和处置混在一起。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import replace

import capability
import opinfer
import opsnap
import wlm
from model import DIM_OPERATOR, DimResult, degraded


def _usable(d: DimResult) -> bool:
    return d.available and bool(d.rows)


def _wlm_clause(cap, wlm_dim: DimResult, historical: bool) -> str:
    """WLM 这条路为什么没用上(一句事实)。参数原因返回空串:报告末尾的附注说。"""
    if capability.param_facts(cap, historical):
        return ""
    if not wlm_dim.available:
        return "算子级资源跟踪没取到（%s）" % wlm.strip_l5_tail(wlm_dim.note)
    return "算子级资源跟踪的视图这次是空的"


def _prefixed(d: DimResult, clause: str) -> DimResult:
    return replace(d, note="%s。%s" % (clause.rstrip("。"), d.note)) if clause else d


def _blind(clauses) -> DimResult:
    reasons = [c.rstrip("。") for c in clauses if c]
    return degraded(DIM_OPERATOR, "；".join(reasons) + wlm.L5_TAIL)


def live(runner, cat, cap, th, top: int, activity: dict) -> DimResult:
    """snapshot 的 L5。"""
    w = wlm.collect_operator(runner, cat, cap, th, top)
    if _usable(w):
        return w
    clause = _wlm_clause(cap, w, historical=False)
    snap = opsnap.collect(runner, cat, th, activity)
    if _usable(snap):
        return _prefixed(snap, clause)
    stat = opinfer.collect(runner, cat, th, top)
    if _usable(stat):
        why = "；".join(c.rstrip("。") for c in (clause, snap.note) if c)
        return _prefixed(stat, "%s，改看 SQL 的排序 / 哈希连接统计（不是此刻的快照）" % why)
    return _blind((clause, snap.note, stat.note))


def candidates_from(l4: DimResult) -> tuple:
    """L4 取自 SQL 执行历史时,它的 ((unique_sql_id, 单条内存, SQL), …) —— 这一来源的 query_id 就是
    statement_history.unique_query_id,能去取执行计划;WLM 的 queryid 不是,不传。列序照 wlm._history_dim 的表头。"""
    if l4.source != wlm.HIST_SOURCE or not l4.rows:
        return ()
    return tuple((str(r[0]), str(r[3]), str(r[-1])) for r in l4.rows)


def history(runner, cat, cap, th, top: int, l4: DimResult) -> DimResult:
    """history 的 L5。"""
    w = wlm.collect_operator(runner, cat, cap, th, top, historical=True)
    if _usable(w):
        return w
    clause = _wlm_clause(cap, w, historical=True)
    stat = opinfer.collect(runner, cat, th, top, candidates=candidates_from(l4))
    if _usable(stat):
        return _prefixed(stat, clause)
    return _blind((clause, stat.note))
