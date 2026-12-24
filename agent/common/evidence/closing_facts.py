"""正常写作和截止收尾共用的实测摘录。保留每个读数的来源、对象和时间，不拼窗口。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Tuple

from . import catalog_focus, row_closure
from .ledger import EvidenceItem, EvidenceLedger
from .key_readings import XID_SPAN_METRICS
from ..skillrecord import analyze_moment
from ..skillrecord.udfcond import VOLATILITY_METRIC, CALLS_METRIC, CALLS_CAP_METRIC

_XID = re.compile(r"事务号|回收|复制槽|建表|临时表|\bxid\b|xmin|vacuum", re.I)
_UDF = re.compile(r"函数|逐行|过滤|耗时|查询|变慢|cpu", re.I)
_IDENT = r"[A-Za-z_][\w$]{0,62}"
_SLOT = re.compile(r"复制槽 (" + _IDENT + ")", re.ASCII)
_NAME = re.compile(_IDENT + r"(?:\." + _IDENT + r")?", re.ASCII)
_NUMBER = re.compile(r"\d{1,30}(?:\.\d+)?", re.ASCII)
_STAMP = re.compile(r"[\d:/+ .TZ-]{1,40}")
_SLOT_CHECK = ("请 DBA 核对该槽的下游消费、活跃状态和连续采样的回收下界。catalog_xmin 限制系统目录清理，不能与普通 xmin 混用。若确认是已废弃的逻辑复制槽，"
               "先由业务方核实订阅和重建代价，仅在下游负责人确认停用并获审批后，才可由 DBA 人工调用 pg_drop_replication_slot 移除该槽。误删可能使下游需要重新初始化。"
               "在用或下游不明的槽必须保留。复查系统目录冻结水位、最老 catalog_xmin、跨度和原操作是否恢复。")
_FUNCTION_CHECK = ("请 DBA 对照过滤条件和实际计划核实函数是否逐行调用，并分开比较调用开销和语句跟踪开销。"
                   "只有当前调用采样时，无法据此确定整个时段的 CPU 贡献。")


@dataclass(frozen=True)
class Fact:
    id: str
    source: str
    objects: Tuple[str, ...]
    ts: str
    metric: str
    text: str
    next_step: str = ""


def measured(item: EvidenceItem) -> bool:
    return item.kind == "measured" and item.confirmed is True and bool(re.fullmatch(r"E[0-9]+", item.id))


def bounded(rows: Iterable[Fact], byte_limit: int) -> Tuple[Fact, ...]:
    kept, seen = [], set()
    for row in rows:
        size = len(row.text.encode("utf-8")) + int(bool(kept))
        if row.text not in seen and size <= byte_limit:
            kept.append(row)
            seen.add(row.text)
            byte_limit -= size
    return tuple(kept)


_SHIFT = re.compile(r"([\d: -]{13,19}) 那一小时起换了计划,变化前\(([\d: -]{13,19})\)是 ([a-zA-Z0-9_$./\" -]{3,512}),变化后是 ([a-zA-Z0-9_$./\" -]{3,512})")
_JOIN = re.compile(r"\b(Hash Join|Nested Loop|Merge Join)\b", re.I)
_ROWS = re.compile(r"少估最严重的扫描节点:[\w.$]+ 估算 (\d+) 行、实际 (\d+) 行")
_MEMORY = re.compile(r"\d+(?:\.\d+)?\s*(?:[KMGT]i?B|B)", re.I)
_PROCEDURE = re.compile(r"\bSQL=call (" + _IDENT + r"(?:\." + _IDENT + r")?)\(", re.I | re.ASCII)


def _plan_fact(it):
    # 台账把实测句接在目录后面，不能从用户 SQL 或计划文本抽取结论。
    extra = it.summary.rpartition("。已核对索引目录")[2] if "。已核对索引目录" in it.summary else ""
    sql = re.search(r"。本次语句的编号\(unique_sql_id\):(-?\d+)。", extra)
    parts = extra.partition(analyze_moment.CHANGE_HEAD)[2].partition("。")[0]
    changed = list(_SHIFT.finditer(parts))
    if not sql or not changed:
        return None
    latest = changed[-1]
    old, new = _JOIN.search(latest[3]), _JOIN.search(latest[4])
    if not old or not new or old[0] == new[0]:
        return None
    text = f"语句 {sql[1]} 的执行历史显示，{latest[2]} 计划中的 {old[0]} 在 {latest[1]} 那一小时变为 {new[0]}。"
    rows = _ROWS.search(parts)
    if rows:
        text += f"变化后的扫描节点估算 {rows[1]} 行、实际 {rows[2]} 行。"
    if analyze_moment.SKEW_HEAD in extra:
        text += "列统计提示通用计划可能低估倾斜值，仍需对照实际绑定值和运行态计划。"
    follow = ("先由调度负责人评估暂停新增并发和重试，避免延长超时使资源被占用更久。"
              "请 DBA 按同组绑定值核实运行态计划、缓存方式和统计收集时刻。若内层随外层逐行访问，"
              "外层少估可能放大重复读取。对照装载和统计更新时间，审批后评估更新统计信息或定向修正计划。在隔离环境对比通用和定制计划的实际耗时及读量，再评估审批修复。")
    return Fact(it.id, it.source, it.objects, it.ts, it.metric, text, follow)


def _fact(it: EvidenceItem, question: str):
    value, stamp = str(it.value), it.ts or ""
    if not it.objects or (stamp and not _STAMP.fullmatch(stamp)):
        return None
    label = stamp + "，" if stamp else "本次检查，"
    if catalog_focus.topic(question):
        detail = catalog_focus.change_line(it, question)
        return Fact(it.id, it.source, it.objects, stamp, it.metric, detail) if detail else None
    reading = row_closure.reading(it, question)
    if reading:
        return Fact(it.id, it.source, it.objects, stamp, it.metric, *reading)
    source = it.source.split(" ", 1)[0]
    if (source in ("record:gaussdb-changes", "record:gaussdb-config") and
            it.objects[0] == "instr_unique_sql_track_type" and it.metric in ("新值", "现值") and
            value in ("all", "top", "none") and _UDF.search(question)):
        old = re.search(r"旧值=(all|top|none)(?=，|）)", it.summary) if it.metric == "新值" else None
        change = f"从 {old[1]} 变为 {value}" if old else f"的{it.metric}为 {value}"
        text = f"{label}instr_unique_sql_track_type {change}。"
        follow = ("用同一语句、绑定值和并发度，分段比较跟踪变更前后单次耗时、执行次数及 CPU。"
                  "区分过滤函数逐行调用与跟踪内部语句的额外开销，单凭先后关系不能确定贡献。请 DBA 先核实跟踪用途及 SQL PATCH 依赖，审批后再评估恢复原值并复测。")
        return Fact(it.id, it.source, it.objects, stamp, it.metric, text, follow)
    if source == "sqltune.plan" and it.metric == "observed_plan" and re.search("超时|查询|计划|变慢|批量|跑批", question):
        return _plan_fact(it)
    if (source == "record:gaussdb-memanalyze" and it.category == "L3 会话" and it.metric == "已用"
            and "内存" in question and re.fullmatch(r"\d+(?:\.\d+)?", it.objects[0]) and _MEMORY.fullmatch(value)):
        proc = _PROCEDURE.search(it.summary)
        label_proc = f"正在调用 {proc[1]}，" if proc else ""
        text = f"{label}会话 {it.objects[0]} {label_proc}已用内存 {value}。"
        follow = ("请 DBA 复采该会话和动态内存，核对作业、实际入参与开始时间是否早于峰值。"
                  "由应用负责人评估暂停后续批次，避免并发放大。核实事务和回滚影响后再决定是否人工中止。"
                  "比较结束后和下批同阶段用量，单个快照不足以判断泄漏。同时核对备库健康与切换风险。")
        return Fact(it.id, it.source, it.objects, stamp, it.metric, text, follow)
    if (source in ("record:gaussdb-vacuum", "record:gaussdb-health") and it.metric in XID_SPAN_METRICS
            and _XID.search(question) and len(it.objects) == 1 and _SLOT.fullmatch(it.objects[0])
            and _NUMBER.fullmatch(value)):
        text, follow = f"{it.objects[0]} 的{it.metric}为 {value}。", _SLOT_CHECK
    elif (source in ("record:gaussdb-sqltune", "record:gaussdb-procinfo") and _UDF.search(question)
          and it.metric in (VOLATILITY_METRIC, CALLS_METRIC, CALLS_CAP_METRIC)
          and _NAME.fullmatch(it.objects[0])
          and (_NUMBER.fullmatch(value) or (it.metric == VOLATILITY_METRIC and
               re.fullmatch(r"(?:不是 )?(?:volatile|stable|immutable)(?:（[\w /；]+）)?", value)))):
        text, follow = f"计划条件里的函数 {it.objects[0]}，{it.metric}为 {value}。", _FUNCTION_CHECK
    elif (source == "record:gaussdb-procinfo" and it.metric == "call_sec" and _NUMBER.fullmatch(value)
          and len(it.objects) > 1 and re.fullmatch(r"会话 \d+", it.objects[0])
          and _NAME.fullmatch(it.objects[1]) and _UDF.search(question)):
        text = f"{it.objects[0]} 正在调用 {it.objects[1]}，采样时调用耗时 {value} 秒。"
        follow = _FUNCTION_CHECK
    else:
        return None
    return Fact(it.id, it.source, it.objects, stamp, it.metric, label + text, follow)


def select_facts(ledger: EvidenceLedger, *, cited=(), primary=(), byte_limit=1024) -> Tuple[Fact, ...]:
    """仅解析有对象约束的公开字段，不把任意 SQL、摘要或知识库原文转入缺证结论。"""
    rows = []
    for it in ledger.items:
        if measured(it):
            fact = _fact(it, ledger.query_text or "")
            if fact:
                rows.append(fact)
    wanted, refs = set(primary), set(cited)
    rows.sort(key=lambda row: (not wanted.intersection(row.objects), row.id not in refs,
                               row.metric == "call_sec", row.metric not in ("observed_plan", "catalog_xmin 与当前事务号的差值")))
    # 同一来源大量重复读数不能挤掉参数变化、计划或异类实测。
    first, rest, seen = [], [], set()
    for row in rows:
        (rest if row.metric in seen else first).append(row)
        seen.add(row.metric)
    return bounded(first + rest, byte_limit)[:4]
