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
               "先由业务方核实订阅和重建代价，仅在下游负责人确认停用并获审批后，才可由 DBA 人工移除该槽。误删可能使下游需要重新初始化。"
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
              "外层少估可能放大重复读取。自动分析更新统计信息后可能使缓存计划失效并触发重新规划，需将装载、统计更新和切换时刻对齐，区分统计过期与参数倾斜。"
              "在隔离环境对比通用和定制计划的耗时及读量。若确认为参数敏感，验证不同取值的回归风险后，"
              "由 DBA 经审批对单条语句评估 SQL PATCH 或定制计划。上线后复看耗时及读量，异常时撤销变更。")
    return Fact(it.id, it.source, it.objects, it.ts, it.metric, text, follow)


def _slot_floor(it):
    """只还原同一个槽的绝对水位，差值须与首条实测和台账数值均相符。"""
    if it.metric != "catalog_xmin 与当前事务号的差值":
        return ""
    number = r"([0-9]{1,3}(?:,[0-9]{3}){1,6}|[0-9]{1,20})"
    pattern = (r"；" + re.escape(it.objects[0]) + r" 的 catalog_xmin（" + number + r"）挡住回收下限，导致与当前事务号 "
               + number + " 相差 " + number + " 个，")
    match = re.search(pattern, it.summary)
    if not match:
        return ""
    floor, current, span = (int(v.replace(",", "")) for v in match.groups())
    if current - floor != span or str(span) != str(it.value):
        return ""
    limit = "，已超过单页事务号跨度上限 2^32 − 1" if span > 2**32 - 1 else ""
    return (f"{it.objects[0]} 的 catalog_xmin = {floor}，与当前事务号 {current} 相差 {span}{limit}。"
            "该槽限制系统目录清理和冻结，建表写入系统目录也会受到影响。")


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
        if stamp and it.metric == "新值":
            label = f"截至 {stamp} 的快照对比显示，"
        text = f"{label}instr_unique_sql_track_type {change}。"
        follow = ("用同一语句、绑定值和并发度，分段比较跟踪变更前后单次耗时、执行次数及 CPU。"
                  "区分过滤函数逐行调用与跟踪内部语句的额外开销，单凭先后关系不能确定贡献。请 DBA 先核实跟踪用途及 SQL PATCH 依赖，审批后再评估恢复原值并复测。")
        return Fact(it.id, it.source, it.objects, stamp, it.metric, text, follow)
    if source == "sqltune.plan" and it.metric == "observed_plan" and re.search("超时|查询|计划|变慢|批量|跑批", question):
        return _plan_fact(it)
    if (source == "record:gaussdb-memanalyze" and it.category == "L2 内存上下文"
            and "内存" in question and len(it.objects) == 1 and it.metric == f"context {it.objects[0]} 占比"
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_ ]{0,62}", it.objects[0]) and re.fullmatch(r"[0-9.]+%", value)):
        size = re.search(r"发现 MEM_CONTEXT_DOMINANT，[^；]{1,80}；该 context 已用 ([0-9.]+ [KMGT]?B)，"
                         r"占本次采集全部 context 内存的 ([0-9.]+%)", it.summary)
        if size and size[2] == value and _MEMORY.fullmatch(size[1]):
            text = (f"本次采集的内存上下文中，{it.objects[0]} 已用 {size[1]}，占 {value}。"
                    "这是上下文汇总，不能直接归到单个会话，也不能与会话读数相加。")
            return Fact(it.id, it.source, it.objects, stamp, it.metric, text, "请 DBA 复采同一会话的上下文明细和增长趋势。")
    if (source == "record:gaussdb-memanalyze" and it.category == "L3 会话" and it.metric == "已用"
            and "内存" in question and re.fullmatch(r"\d+(?:\.\d+)?", it.objects[0]) and _MEMORY.fullmatch(value)):
        proc = _PROCEDURE.search(it.summary)
        label_proc = f"正在调用 {proc[1]}，" if proc else ""
        job = "JobWorker " if "，应用=JobWorker，状态=active，SQL=call " in it.summary else ""
        text = f"{label}{job}会话 {it.objects[0]} {label_proc}已用内存 {value}。"
        follow = ("请 DBA 复采该会话和动态内存，核对作业、实际入参与开始时间是否早于峰值。复核过程源码的循环、WHEN OTHERS 是否吞掉异常并继续申请内存。"
                  "由作业负责人评估延迟影响，获批后人工暂停相关作业的后续调度，避免重复触发。核实事务和回滚影响后再决定是否人工中止。"
                  "比较结束后和下批同阶段用量，单个快照不足以判断泄漏。同时核对备库健康与切换风险。")
        return Fact(it.id, it.source, it.objects, stamp, it.metric, text, follow)
    if (source in ("record:gaussdb-vacuum", "record:gaussdb-health") and it.metric in XID_SPAN_METRICS
            and _XID.search(question) and len(it.objects) == 1 and _SLOT.fullmatch(it.objects[0])
            and _NUMBER.fullmatch(value)):
        floor = _slot_floor(it)
        text, follow = floor or f"{it.objects[0]} 的{it.metric}为 {value}。", _SLOT_CHECK
        if floor and "处置[需人工执行]：这个槽不活跃" in it.summary:
            text += "本次该槽不活跃，仅凭快照不能判定已废弃。"
            follow = follow.replace("人工移除该槽", "人工调用 pg_drop_replication_slot 移除该槽")
            follow += "请保留其他在用或用途不明的槽，复核普通 VACUUM 后系统目录的回收进展。"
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


def session_limits(ledger: EvidenceLedger) -> Tuple[Fact, ...]:
    """超时值可以为零，库级和本连接配置不能替代别的会话；字段与登录档案须一致。"""
    if ledger.is_inspect or not re.search(r"空闲事务|事务(?:中|内)空闲|挂着|没提交|未提交|idle in transaction", ledger.query_text or "", re.I):
        return ()
    from ..env_profile.expectations import timeout_setting
    result = []
    for it in ledger.items:
        if (not measured(it) or it.source != "env.profile" or it.category != "configuration"
                or len(it.objects) != 1 or it.objects[0] not in ("idle_in_transaction_session_timeout", "session_timeout")
                or it.metric != it.objects[0] + "_seconds" or type(it.value) not in (int, float)
                or not _NUMBER.fullmatch(str(it.value))):
            continue
        text = timeout_setting(it.objects[0], it.value, connection=it.summary.startswith("当前连接配置 "))
        if it.summary == text:
            result.append(Fact(it.id, it.source, it.objects, it.ts, it.metric, text + "。",
                               "请 DBA 单独核对目标应用会话的超时设置和事务归还路径。"))
    return tuple(result)


def select_facts(ledger: EvidenceLedger, *, cited=(), primary=(), byte_limit=1024) -> Tuple[Fact, ...]:
    """仅解析有对象约束的公开字段，不把任意 SQL、摘要或知识库原文转入缺证结论。"""
    rows = []
    question = ledger.query_text or ""
    targets = {it.objects[1] for it in ledger.items if measured(it) and len(it.objects) == 2
               and it.source == "record:gaussdb-sqltune" and it.metric == VOLATILITY_METRIC
               and _NAME.fullmatch(it.objects[0]) and re.fullmatch(r"[0-9]{1,20}", it.objects[1])}
    procedures = {m[1] for it in ledger.items if "内存" in question and measured(it)
                  and it.source.split(" ", 1)[0] == "record:gaussdb-memanalyze" and it.category == "L3 会话"
                  and it.metric == "已用" and (m := _PROCEDURE.search(it.summary))}
    for it in ledger.items:
        if measured(it):
            if (it.source == "record:gaussdb-procinfo" and it.category == "过程结构问题（静态扫描）"
                    and it.metric == "结构问题（swallowed_exception_in_loop）" and len(it.objects) == 1
                    and it.objects[0] in procedures and re.fullmatch(r"第 [0-9]{1,8} 行", str(it.value))):
                clause = "WHEN OTHERS " if re.search(r"片段=WHEN\s+OTHERS\b", it.summary, re.I) else ""
                text = (f"{it.objects[0]} 的源码静态检查在{it.value}发现循环内的 {clause}异常处理可能吞掉异常。"
                        "尚未证实本次运行进入该分支。")
                rows.append(Fact(it.id, it.source, it.objects, it.ts, it.metric, text, "请应用方核对失败日志和循环的退出条件。"))
                continue
            if (_UDF.search(question) and len(targets) == 1 and len(it.objects) == 1
                    and it.objects[0] in targets and it.source.startswith("record:gaussdb-topsql span ")
                    and it.category == "Top SQL（时段增量）" and it.metric == "avg_ms"
                    and _NUMBER.fullmatch(str(it.value)) and it.ts and _STAMP.fullmatch(it.ts)):
                # 每次实测保留各自的证据编号和窗口终点，不把两份材料合成一个引用。
                text = f"语句 {it.objects[0]} 截至 {it.ts} 的时段平均耗时 {it.value} ms。"
                rows.append(Fact(it.id, it.source, it.objects, it.ts, it.metric, text, _FUNCTION_CHECK))
                continue
            fact = _fact(it, question)
            if fact:
                rows.append(fact)
    wanted, refs = set(primary), set(cited)
    rows.sort(key=lambda row: (not wanted.intersection(row.objects), row.id not in refs,
                               row.metric == "call_sec", row.metric != "已用", row.metric not in ("observed_plan", "catalog_xmin 与当前事务号的差值",
                                                                            "新值", VOLATILITY_METRIC, "avg_ms")))
    # 同一来源大量重复读数不能挤掉参数变化、计划或异类实测。
    first, rest, seen = [], [], set()
    for row in rows:
        key = (row.metric, row.ts[:10] if row.metric == "avg_ms" else "")
        (rest if key in seen else first).append(row)
        seen.add(key)
    ordered = first + rest
    return bounded(ordered[:2] + list(session_limits(ledger)) + ordered[2:], byte_limit)[:4]
