"""从指定时段落表的 ASP 样本提取能被主诊证据门复核的阻塞链。"""
from __future__ import annotations

import re

from .. import histchain
from .dispatch import _extract_sql_objects


LOCK_QUESTION = re.compile(r"阻塞|锁等待|持锁|锁链|谁.{0,4}[挡堵拦]|谁.{0,4}被锁|\bblock(?:ed|ing)?\b", re.I)
SOURCE = "triage.historical_lock_chain"


def evidence(report):
    if not isinstance(report, histchain.HistReport) or report.unavailable or report.truncated:
        return
    # 挡住的会话数在全部阻塞对上数:链条数有上限(MAX_CHAINS),只数链上的会话会少算(阻塞对多于链条上限时差得很多)。
    blocked_by_root = report.blocked()
    for root in report.roots:
        chains = [c for c in report.chains if c.path[-1] == root]
        chain = max(chains, key=lambda c: c.wait_s or 0)
        if any(p.waiter == root and p.first <= chain.last and p.last >= chain.first for p in report.pairs):
            continue  # 环上的会话不是已核实的根。
        if not (report.begin <= chain.first <= chain.last <= report.end) or not all(pid > 0 for pid in chain.path):
            continue
        holder, waiter = report.session(root), report.session(chain.path[0])
        owner = holder.app if holder and holder.app else ""
        waiting_app = waiter.app if waiter and waiter.app else ""
        objects = tuple(dict.fromkeys(filter(None, (str(root), owner, str(chain.path[0]), waiting_app,
                                                    *_extract_sql_objects(chain.query)))))
        owner_label = f" {owner} 的" if owner else ""
        waiter_label = f" {waiting_app} 的" if waiting_app else ""
        observed = f"落表采样 {chain.first} 至 {chain.last}，持锁方{owner_label}会话 {root}"
        if holder and holder.state:
            observed += f"（窗内最后状态 {holder.state}）"
        observed += f"挡住等待方{waiter_label}会话 {chain.path[0]}，阻塞链（等待方到根）" + " → ".join(map(str, chain.path))
        blocked = blocked_by_root[root]
        if blocked > 1:
            observed += f"，该根直接或间接挡住 {blocked} 个会话"
        if chain.lock:
            observed += "，等待 " + chain.lock
        if chain.wait_s is not None:
            observed += f"，按采样估算约 {chain.wait_s:g} 秒"
        if chain.query:
            observed += "，等待方语句 " + chain.query
        yield dict(summary=observed, metric="historical_root_waiters", value=blocked,
                   objects=objects, ts=chain.first)
