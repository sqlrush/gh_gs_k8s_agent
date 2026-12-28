"""巡检材料中的时间线。只摘录允许写入正文的事实，各时钟与单位保持原样。"""
from __future__ import annotations

import re
from typing import Tuple

from ..evidence import db_clock_text
from ..evidence.closing_facts import Fact, bounded, measured
from ..evidence.inspect_gate import cited_ids

_TOPICS = tuple(re.compile(p, re.I) for p in (
    r"节点故障|主机故障|异常节点|alarm.records|告警记录",
    r"同步提交|同步备|standby_names|synchronous_commit|SyncRep|TPS",
    r"work_mem|参数模板修改|落盘|临时文件",
    r"统计信息|估算行数|计划变更|换计划|计划变化|plan_shift|sql_delta",
    r"锁等待|阻塞|根会话|lock_chain|排他锁|空闲事务",
    r"动态内存|内存上下文|running_mem|HashBatchContext|内存占比",
    r"告警|达到峰值|基线|峰值",
))
_FIRST = re.compile(r"首次[：: ]*(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_UNSAFE = re.compile(r"(?i)\b(?:password|client_addr|secret|token|authorization)\s*[:=]|(?:\d{1,3}\.){3}\d{1,3}")


def timeline_facts(ledger, judgment, *, visible=None, byte_limit=1800) -> Tuple[Fact, ...]:
    if not ledger.is_inspect:
        return ()
    allowed = set(cited_ids(judgment)) if visible is None else visible
    groups = {}
    for it in ledger.items:
        if it.id not in allowed or not measured(it) or not it.source.startswith(("api:", "record:", "triage.", "sql:")):
            continue
        summary = " ".join(it.summary.split())
        if not summary or _UNSAFE.search(summary):
            continue
        fields = f"{it.source} {it.category} {it.metric} {summary}"
        topic = next((i for i, p in enumerate(_TOPICS) if p.search(fields)), None)
        if topic is None:
            continue
        platform = it.source.startswith("api:")
        first = _FIRST.search(summary) if platform else None
        stamp = first[1] if first else _db_stamp(it.ts, ledger.instance_key)
        when = stamp + " " if stamp and stamp not in summary else ""
        channel = "平台" if platform else "库内"
        # 只按完整句子摘录。句子过长则留编号，防止截在数字和单位之间。
        excerpt = summary if len(summary) <= 170 else summary.partition("。")[0]
        if len(excerpt) > 170:
            excerpt = "按下方同编号原文核对"
        text = f"[{it.id}] {channel} {when}{excerpt}"
        groups.setdefault(topic, []).append(Fact(it.id, it.source, it.objects, stamp, it.metric, text))
    # 不让同一维度的反复采样淹没其他来源，优先首次和末次。
    candidates = []
    for rows in groups.values():
        rows.sort(key=lambda r: (not r.ts, r.ts))
        candidates.append((rows[0], rows[-1], *rows[1:-1]))
    ordered = (rows[i] for i in range(4) for rows in candidates if i < len(rows))
    return tuple(sorted(bounded(ordered, byte_limit), key=lambda r: (not r.ts, r.ts)))


def _db_stamp(ts, instance):
    """库内事实的采集时刻按库钟点写;带时区的容器钟点换不了就不写钟点(v1.7.7 P4c)。"""
    text, on_db = db_clock_text.to_db(ts, instance)
    return text if on_db else ""


def history_hint(ledger) -> Tuple[Fact, ...]:
    """没有成功提交判断时，只摘取同一条执行历史里能核实的估算偏差。"""
    from ..triage import potential, window_sql

    shifts = [it for it in window_sql.shift_items(ledger.items)
              if measured(it) and it.source in (window_sql.HISTORY_SOURCE, window_sql.SOURCE)]
    if len(shifts) != 1:
        return ()
    row = shifts[0]
    sid = str(row.objects[0])
    mis = window_sql.misestimate_of(row)
    if not mis or not re.fullmatch(r"-?\d{1,20}", sid) or not re.fullmatch(r"[A-Za-z_][\w$.]{0,126}", mis[0], re.ASCII):
        return ()
    if mis[1] >= mis[2] or not any(mis[0] in (name, name.rsplit(".", 1)[-1]) for name in row.objects[1:]):
        return ()
    before, after = row.baseline, row.value
    if row.source == window_sql.HISTORY_SOURCE:
        if not isinstance(row.value, dict) or str(row.value.get("sql_id")) != sid:
            return ()
        before, after = row.value.get("before_ms"), row.value.get("during_ms")
    if not all(re.fullmatch(r"\d{1,14}(?:\.\d+)?", str(v)) for v in (before, after)) or not 0 < float(before) < float(after):
        return ()
    text = (f"[{row.id}] 语句 {sid} 的执行计划改变，单次平均耗时从 {before} ms 增至 {after} ms。"
            f"新计划对 {mis[0]} 估算 {mis[1]} 行、实际 {mis[2]} 行。少估可能改变连接方式，"
            f"需核实统计信息是否过期或数据分布是否倾斜。{potential.RECUR}，有复发风险。")
    step = "请 DBA 核对数据装载和统计采集的先后、相同参数下的计划与耗时。若确认统计信息滞后，请评估在业务库低峰重新收集统计信息的必要性、采样负载、计划变化风险及审批条件。下次执行前复核统计更新时间和估算偏差，防止同类慢计划复发。"
    return (Fact(row.id, row.source, row.objects, row.ts, row.metric, text, step),)
